"""Watchdog worker (owner: A). Runs as the compose service `watchdog` from the inventory image.

TODO (A): every sim-hour compute at_risk = units - velocity_per_hour x hours_to_expiry (velocity = mean of the
last 3 sim-hours), publish checkpoint.due (no repeat for a batch within 2 sim-hours), and day.closed at day end.
"""
import logging
import time

from .settings import settings


def main() -> None:
    logging.basicConfig(level=settings.log_level)
    log = logging.getLogger("watchdog")
    log.warning("watchdog stub: TODO (A)")
    while True:  # keep the container up until A implements the loop
        time.sleep(3600)


if __name__ == "__main__":
    main()
