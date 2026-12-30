"""The zone times are printed in, for everything the owner reads.

Every instant in this package is held, compared and stored in UTC. The owner
trades from South Africa, so a time on a report, a page or a terminal line that
stays in UTC has to be converted in the reader's head, and getting that wrong
means entering two hours into or out of a news window. This module is the one
place that turns a stored instant into a printed one.

It imports only the standard library, and nothing here is used for arithmetic.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

__all__ = ["SAST", "to_sast"]

SAST: timezone = timezone(timedelta(hours=2), "SAST")
"""South African Standard Time, UTC+2.

A fixed offset is exact here because South Africa does not change its clocks.
It is named, so ``%Z`` prints ``SAST``. The machine's own zone is not read: a
report is committed and a page is opened on a phone, and neither may say a
different hour because of where it was built. `zoneinfo` is not used because
Windows ships no zone database.
"""


def to_sast(moment: datetime) -> datetime:
    """Convert an instant to SAST for printing.

    Args:
        moment: An aware datetime in any zone.

    Returns:
        The same instant in `SAST`.

    Raises:
        ValueError: If ``moment`` is naive. ``astimezone`` would assume the
            machine's own zone and print an hour that looks right and is not.

    """
    if moment.utcoffset() is None:
        raise ValueError(f"{moment!r} is naive, so its hour in SAST is not known")
    return moment.astimezone(SAST)
