#!/usr/bin/env python3
"""The simulated charge point lives in ocpp_rest/simbox.py since v0.3 (the
gateway's --sim mode runs it in-process). This keeps the old command working:

    uv run python tools/simbox.py SIM-1 ws://127.0.0.1:9000/OCPP16
"""
from ocpp_rest.simbox import *  # noqa: F401,F403
from ocpp_rest.simbox import main

if __name__ == "__main__":
    main()
