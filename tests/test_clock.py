"""The one conversion between a stored UTC instant and a printed SAST time."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest

from fbe.clock import to_sast


@pytest.mark.parametrize("month", [1, 7])
def test_sast_is_two_hours_ahead_all_year(month: int) -> None:
    """South Africa has no daylight saving, so both halves of the year agree."""
    printed = f"{to_sast(datetime(2026, month, 5, 12, 30, tzinfo=UTC)):%H:%M %Z}"

    assert printed == "14:30 SAST"


def test_a_late_utc_release_prints_on_the_next_day() -> None:
    """23:00 UTC is 01:00 the next morning, so the date has to move too."""
    printed = to_sast(datetime(2026, 12, 30, 23, 0, tzinfo=UTC))

    assert f"{printed:%Y-%m-%d %H:%M}" == "2026-12-31 01:00"


def test_the_instant_is_unchanged_whatever_zone_it_arrives_in() -> None:
    new_york = datetime(2026, 9, 14, 5, 0, tzinfo=timezone(timedelta(hours=-4)))

    assert to_sast(new_york) == new_york
    assert to_sast(new_york).hour == 11


def test_a_naive_time_is_refused() -> None:
    with pytest.raises(ValueError, match="naive"):
        to_sast(datetime(2026, 9, 14, 9, 0))
