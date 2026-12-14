# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0

"""CLI entry point for ``python -m devtools.fleet_sim``."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from devtools.zephyr.e2e.harness import HarnessError

from .config import ConfigError, load_config
from .runner import FleetRunner, FleetSimError

DEFAULT_CONFIG = Path("devtools/fleet_sim/demo.yaml")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m devtools.fleet_sim",
        description="Run a long-lived simulated LwM2M fleet (native_sim + Renode MCUboot).",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG,
        help=f"Path to fleet simulator YAML config (default: {DEFAULT_CONFIG})",
    )
    parser.add_argument(
        "--target",
        default=None,
        help="Named target from the config's targets map (overrides top-level target)",
    )
    args = parser.parse_args(argv)

    try:
        config = load_config(args.config, target=args.target)
        runner = FleetRunner(config)
        runner.run_forever()
    except (ConfigError, FleetSimError, HarnessError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
