"""Small shared helpers: time and JSON."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from decimal import Decimal


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def parse_ts(value) -> datetime | None:
    """OCPP timestamps arrive as ISO 8601 strings, often with a trailing Z."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def iso(dt: datetime | None) -> str | None:
    return None if dt is None else dt.isoformat()


def _default(o):
    if isinstance(o, datetime):
        return o.isoformat()
    if isinstance(o, Decimal):
        return float(o)
    if isinstance(o, (set, frozenset)):
        return sorted(o)
    raise TypeError(f"not JSON serialisable: {type(o).__name__}")


def json_dumps(obj) -> str:
    return json.dumps(obj, default=_default, ensure_ascii=False)


def jsonable(obj):
    """Round-trip through JSON so nested datetimes become strings."""
    return json.loads(json_dumps(obj))
