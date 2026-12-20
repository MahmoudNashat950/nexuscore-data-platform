import argparse
import logging
import math
import os
import signal
from threading import Event

import psycopg

from nexuscore_ingestion.config import MQTTSettings

from .inventory import load_devices
from .publisher import publisher, simulate
from .telemetry import TelemetryGenerator


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Publish NexusCore POC telemetry")
    parser.add_argument(
        "--interval",
        type=float,
        default=os.getenv("SIMULATOR_INTERVAL", "10"),
        help="seconds between readings per device (default 10)",
    )
    parser.add_argument(
        "--max-devices",
        type=int,
        default=os.getenv("SIMULATOR_MAX_DEVICES"),
        help="limit the active inventory",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=os.getenv("SIMULATOR_SEED"),
        help="reproduce measurements for the same schedule and inventory",
    )
    parser.add_argument("--cycles", type=int, help="stop after N inventory passes")
    parser.add_argument("--verbose", action="store_true", help="log each PUBACK")
    args = parser.parse_args(argv)
    if not math.isfinite(args.interval) or args.interval <= 0:
        parser.error("--interval must be finite and positive")
    if args.max_devices is not None and args.max_devices <= 0:
        parser.error("--max-devices must be positive")
    if args.cycles is not None and args.cycles <= 0:
        parser.error("--cycles must be positive")
    return args


def main() -> int:
    args = parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO)
    stop = Event()
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    signal.signal(signal.SIGTERM, lambda *_: stop.set())

    try:
        config = MQTTSettings()
        devices = load_devices(args.max_devices)
        generator = TelemetryGenerator(args.interval, args.seed)
        with publisher(config) as client:
            logging.info(
                "Publishing %d devices every %g seconds to %s at QoS 1",
                len(devices),
                args.interval,
                config.topic,
            )
            count = simulate(
                client, config.topic, devices, generator, stop, args.cycles
            )
            logging.info("Stopped after %d broker confirmations", count)
    except psycopg.Error as exc:
        logging.error(
            "Cannot read inventory (%s). Check database setup.", type(exc).__name__
        )
        return 1
    except (OSError, RuntimeError, ValueError) as exc:
        logging.error("Simulator stopped: %s", exc)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
