"""Internal launcher probe: 10 skips completion; any other status keeps it."""
from __future__ import annotations

import os
from pathlib import Path
import sys

from core.config import load_config, resolve_from_config
from core.console import wait_on_exit
from core.layout import ROOT
from sync_my_saves import parse_args


def main(arguments=None) -> int:
    try:
        args = parse_args(arguments)
        path = Path(args.config).expanduser().resolve() if args.config else ROOT / "config/config.yaml"
        config = load_config(path, args.device_config)
        if not config.section("setup").get("configured", True):
            return 0
        logfile = resolve_from_config(config, str(config.section("logging").get("directory", "./logs"))) / "syncmysaves.log"
        if not logfile.is_file() or not os.access(logfile, os.W_OK):
            return 0
        return 0 if wait_on_exit(config.raw) else 10
    except (Exception, SystemExit):
        # A broken profile/runtime must leave its diagnostic visible.
        return 0


if __name__ == "__main__":
    sys.exit(main())
