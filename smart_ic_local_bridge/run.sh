#!/bin/sh
# FILE_BUILD: bld-20261221T0800Z-7a4e9c12 | smart_ic_local_bridge/run.sh
set -eu

export LOCAL_DB_PATH="${LOCAL_DB_PATH:-/data/smart_ic_local.db}"
export LOCAL_LOG_DIR="${LOCAL_LOG_DIR:-/data/logs}"
export PYTHONUNBUFFERED=1

exec python3 - <<'EOF'
import json
import os
import sys
from pathlib import Path

opts_path = Path("/data/options.json")
if opts_path.exists():
    try:
        opts = json.loads(opts_path.read_text(encoding="utf-8"))
        if isinstance(opts, dict):
            if "settings_pin" in opts and opts["settings_pin"] is not None:
                os.environ["SETTINGS_PIN"] = str(opts["settings_pin"])
            if "tz_name" in opts and opts["tz_name"]:
                os.environ["TZ_NAME"] = str(opts["tz_name"])
            if "cron_interval_sec" in opts and opts["cron_interval_sec"] is not None:
                os.environ["CRON_INTERVAL_SEC"] = str(opts["cron_interval_sec"])
            if "debug" in opts:
                os.environ["DEBUG"] = "true" if bool(opts["debug"]) else "false"
    except Exception as exc:
        print(f"Warning: failed to read /data/options.json: {exc}", file=sys.stderr)

os.execv(sys.executable, [sys.executable, "-u", "/app/src/runner.py"])
EOF
# BUILD_END: bld-20261221T0800Z-7a4e9c12 | smart_ic_local_bridge/run.sh | HAOS add-on entrypoint reading /data/options.json
