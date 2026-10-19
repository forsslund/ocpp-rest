"""Entrypoint: `uv run ocpp-rest` or `uv run python -m ocpp_rest`.

    OCPP_PORTS=9000,8011 REST_PORT=8080 uv run ocpp-rest
"""
from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys

from . import __version__
from .app import Service
from .config import Settings

log = logging.getLogger("ocpp-rest")


def configure_logging(level: str) -> None:
    logging.basicConfig(level=getattr(logging, level.upper(), logging.INFO), stream=sys.stdout,
                        format="%(asctime)s %(levelname)-5s %(name)s %(message)s",
                        datefmt="%H:%M:%S")
    logging.getLogger("ocpp").setLevel(logging.WARNING)        # we keep our own wire log
    logging.getLogger("websockets").setLevel(logging.WARNING)
    logging.getLogger("aiohttp").setLevel(logging.WARNING)


def startup_warnings(settings: Settings) -> None:
    log.info("database %s", os.path.abspath(settings.database_path))
    if not settings.api_key:
        log.warning("OCPP_REST_API_KEY is unset -- the REST API accepts every caller")
    if settings.admission == "open":
        log.info("admission OPEN: unknown charge points are admitted unclaimed (max %s unclaimed, "
                 "%s new ids per address per hour); claim them with PUT /chargers/{id}",
                 settings.max_unclaimed, settings.new_ids_per_ip_per_hour)
    else:
        log.info("admission CLOSED: unknown charge points get 404")
    if settings.accept_all_tags:
        log.warning("OCPP_ACCEPT_ALL_TAGS=true -- every idTag is authorized (dev only)")
    if settings.safety_net:
        log.info("safety net ON: %g A/%s-phase after %s s without refresh (re-issue every %g s). "
                 "Unverified on hardware.", settings.safety_fallback_amps,
                 settings.safety_fallback_phases, settings.safety_window_s, settings.refresh_interval_s)
    else:
        log.warning("SAFETY_NET=off -- single-period Relative TxProfiles (the v0.1 behaviour)")


async def _main(settings: Settings) -> None:
    log.info("ocpp-rest %s", __version__)
    service = Service(settings)
    await service.start()
    startup_warnings(settings)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # pragma: no cover -- non-POSIX
            pass
    await stop.wait()
    log.info("shutting down")
    await service.stop()


def run() -> None:
    settings = Settings.from_env()
    configure_logging(settings.log_level)
    try:
        asyncio.run(_main(settings))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    run()
