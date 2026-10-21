"""The raw wire log as files (architecture §4.3): every OCPP message, both
directions, as sent or received, in

    <WIRE_LOG_DIR>/<chargepoint>/<YYYY-MM-DD>.jsonl      (UTC date)

one JSON object per line, the same format as the replay fixtures in
tests/fixtures/:

    {"ts": "2026-08-26T09:09:15.901677+00:00", "cp": "SIM-AURA-6", "dir": "in", "msg": "[2,\\"...\\",...]"}

A box's AuthorizationKey is never written (`redact`); everything else is
verbatim. It is data for debugging hardware, not state: nothing reads it
back except GET /wire and people with `grep`/`jq`. Files older than
WIRE_LOG_RETENTION_DAYS are deleted by the hourly prune.

Appends are synchronous on the event loop: one small buffered write per
message, which is cheaper than the database insert it replaces.
"""
from __future__ import annotations

import json
import logging
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, unquote

from .auth import redact_config
from .util import parse_ts

log = logging.getLogger("ocpp-rest.wire")


def dir_name(cp_id: str) -> str:
    """A charge point id as one safe path component. Ids come from the URL
    of a box we may not know yet (open admission), so '/' and '..' must
    never reach the filesystem. Percent-encoding is reversible and leaves
    ordinary ids ('SIM-AURA-6') readable."""
    return quote(cp_id, safe="-_~").replace(".", "%2E")


def redact(message: str) -> str:
    """A ChangeConfiguration of AuthorizationKey with its value hidden; every
    other message unchanged."""
    if "authorizationkey" not in message.lower():
        return message
    try:
        msg = json.loads(message)
    except ValueError:
        return message
    if isinstance(msg, list) and len(msg) == 4 and msg[0] == 2:
        redacted = redact_config(msg[2], msg[3])
        if redacted is not msg[3]:
            return json.dumps([*msg[:3], redacted])
    return message


class WireLog:
    def __init__(self, directory: str, retention_days: int):
        self.dir = Path(directory)
        self.retention_days = retention_days

    def path_for(self, cp_id: str, day: date) -> Path:
        return self.dir / dir_name(cp_id) / f"{day.isoformat()}.jsonl"

    def append(self, ts: datetime, cp_id: str, direction: str, message: str) -> None:
        ts = ts.astimezone(timezone.utc)
        path = self.path_for(cp_id, ts.date())
        line = json.dumps({"ts": ts.isoformat(), "cp": cp_id, "dir": direction, "msg": redact(message)})
        try:
            with path.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
        except FileNotFoundError:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as f:
                f.write(line + "\n")

    # --- reading (GET /wire) ------------------------------------------------

    def _files_by_day(self, cp_id: str | None) -> dict[date, list[Path]]:
        if not self.dir.is_dir():
            return {}
        dirs = [self.dir / dir_name(cp_id)] if cp_id else [p for p in self.dir.iterdir() if p.is_dir()]
        out: dict[date, list[Path]] = {}
        for d in dirs:
            if not d.is_dir():
                continue
            for f in d.glob("*.jsonl"):
                try:
                    day = date.fromisoformat(f.stem)
                except ValueError:
                    continue
                out.setdefault(day, []).append(f)
        return out

    def read(self, cp_id: str | None, since_ts: datetime | None, limit: int) -> list[dict]:
        """Oldest first, `ts > since_ts`, at most `limit` lines. Blocking --
        call it from a thread."""
        rows: list[dict] = []
        files = self._files_by_day(cp_id)
        for day in sorted(files):
            if since_ts is not None and day < since_ts.astimezone(timezone.utc).date():
                continue
            batch = []
            for f in files[day]:
                for line in f.read_text(encoding="utf-8").splitlines():
                    if not line.strip():
                        continue
                    try:
                        r = json.loads(line)
                        ts = parse_ts(r["ts"])
                    except (ValueError, KeyError, TypeError):
                        continue
                    if ts is None or (since_ts is not None and ts <= since_ts):
                        continue
                    batch.append({"ts": ts, "chargepoint_id": r.get("cp") or unquote(f.parent.name),
                                  "direction": r.get("dir"), "message": r.get("msg")})
            batch.sort(key=lambda r: r["ts"])           # stable: file order within one box
            rows.extend(batch)
            if len(rows) >= limit:
                break
        return rows[:limit]

    # --- retention ----------------------------------------------------------

    def prune(self, now: datetime) -> int:
        """Delete day files older than the retention period; returns how many."""
        cutoff = now.astimezone(timezone.utc).date() - timedelta(days=self.retention_days)
        n = 0
        for day, paths in self._files_by_day(None).items():
            if day >= cutoff:
                continue
            for p in paths:
                try:
                    p.unlink()
                    n += 1
                except OSError as e:
                    log.warning("wire log: could not delete %s: %s", p, e)
        for d in (self.dir.iterdir() if self.dir.is_dir() else []):
            if d.is_dir() and not any(d.iterdir()):
                d.rmdir()
        return n
