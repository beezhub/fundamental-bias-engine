"""``fbe size``: the ticket used at the moment of the trade.

Every money figure asserted here is worked out by hand in the docstring of the
constant that holds it, rather than recomputed from `fbe.risk.position_size`,
because a test that restates the formula holds for any factor and any sign.

The account is in US dollars, which is the owner's account (#349). The engine
has no rate into rand, so a dollar account is the one this command can size
every G10 pair for, and one test pins what it does for a rand account instead.

Nothing reaches the network. The engine's view, the spot rate and the calendar
are each replaced at the seam the command reads them through, and each stand-in
records what it was handed so the tests can pin the date, the pair and whether
the read was cache only.
"""

from __future__ import annotations

import csv
import io
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from fbe.cli import EXIT_BLOCKED, EXIT_UNUSABLE, app
from fbe.datasources.base import SourceError
from fbe.risk import (
    LIMIT_CONCURRENT,
    LIMIT_CORRELATED,
    LIMIT_DAILY_LOSS,
    LIMIT_DRAWDOWN,
    LIMITS,
    LimitCheck,
    LimitReport,
    LimitStatus,
)
from fbe.types import (
    CalendarEvent,
    Conviction,
    CurrencyScore,
    Direction,
    PairBias,
    PositionSize,
)

runner = CliRunner()

INTERFACES = Path(__file__).resolve().parents[1] / "docs" / "interfaces.md"

ANSI = re.compile(r"\x1b\[[0-9;]*m")
"""Colour escapes. CI exports ``FORCE_COLOR``, and they split option names."""

USAGE_ERROR = 2
"""Click's exit code for a value the parser or the command refused."""

NOW = datetime(2026, 10, 14, 10, 0, tzinfo=UTC)
"""The moment every ticket is sized at. Tests must never depend on today."""

ENGINE = PairBias(
    pair="EURUSD",
    base="EUR",
    quote="USD",
    spread=-1.20,
    direction=Direction.SHORT,
    conviction=Conviction.MEDIUM,
    asof=NOW.date(),
    base_score=-0.50,
    quote_score=0.70,
    agreement=0.71,
    tradeable=True,
    blockers=(),
)
"""The engine's filtered view of EURUSD: short at medium conviction."""

EURUSD_SHORT = ["EURUSD", "--entry", "1.0850", "--stop", "1.0888"]
"""A short with a 38 pip stop, the worked example in ``docs/interfaces.md``.

At MEDIUM the ladder sits halfway up the default 1-2% band, 1.5% of 2,000, so
30.00 is intended. EURUSD is quoted in dollars, so one pip on one unit is worth
0.0001 USD with no conversion. 30.00 / (38 x 0.0001) is 7,894.7 units, 0.0789
lots, which the 0.01 step rounds down to 0.07: 7,000 units, risking
7,000 x 38 x 0.0001 = 26.60. Notional is 7,000 x 1.0850 = 7,595.00.
"""

USDJPY_SHORT = ["USDJPY", "--entry", "150.00", "--stop", "150.70"]
"""A short with a 70 pip stop on a yen pair, which needs a rate to price.

One pip is 0.01 yen per unit, which is 0.01 / 150 = 0.0000667 USD at a USDJPY
of 150. 30.00 / (70 x 0.0000667) is 6,428.6 units, 0.0643 lots, rounded down to
0.06: 6,000 units, risking 6,000 x 70 x 0.01 / 150 = 28.00. Notional is
6,000 x 150 / 150 = 6,000 USD. A rate applied the wrong way up would give
risks near 63,000 for the same lots, so the figure pins the direction.
"""

CPI = CalendarEvent(
    title="CPI m/m",
    currency="USD",
    scheduled_for=datetime(2026, 10, 14, 10, 15, tzinfo=UTC),
    impact="high",
)
"""A dollar release fifteen minutes after `NOW`.

Its window opens 30 minutes before and closes 60 after, 09:45 to 11:15 on the
default config, so `NOW` is inside it for every dollar pair.
"""

LATER = CalendarEvent(
    title="Retail Sales m/m",
    currency="USD",
    scheduled_for=datetime(2026, 10, 16, 12, 30, tzinfo=UTC),
    impact="high",
)
"""A release two days out. It sets the horizon past `NOW` and blocks nothing."""

EARLIER = CalendarEvent(
    title="Trade Balance",
    currency="EUR",
    scheduled_for=datetime(2026, 10, 12, 9, 0, tzinfo=UTC),
    impact="high",
)
"""A release two days before `NOW`. Alone, it is a horizon that ends too soon."""


class FakePrices:
    """Stands in for `fbe.datasources.prices.PricesSource`."""

    rates: Mapping[str, float] = {}
    fail: str | None = None
    seen: dict[str, object] = {}

    def __init__(self, config: object) -> None:
        FakePrices.seen["offline"] = getattr(config, "offline", None)

    def spot(self, pair: str, on: date | None = None) -> float | None:
        FakePrices.seen.setdefault("pairs", []).append(pair)  # type: ignore[union-attr]
        if FakePrices.fail is not None:
            raise SourceError(FakePrices.fail)
        return FakePrices.rates.get(pair)

    def close(self) -> None:
        FakePrices.seen["closed"] = True


class FakeCalendar:
    """Stands in for `fbe.datasources.CalendarSource`."""

    events_held: Sequence[CalendarEvent] = ()
    fail: str | None = None
    seen: dict[str, object] = {}

    def __init__(self, config: object) -> None:
        FakeCalendar.seen["offline"] = getattr(config, "offline", None)

    def events(
        self,
        currencies: Sequence[str],
        start: datetime,
        end: datetime,
        min_impact: str = "low",
    ) -> Sequence[CalendarEvent]:
        if FakeCalendar.fail is not None:
            raise SourceError(FakeCalendar.fail)
        return [
            event
            for event in FakeCalendar.events_held
            if event.currency in currencies and start <= event.scheduled_for < end
        ]

    def horizon(self) -> datetime | None:
        if FakeCalendar.fail is not None:
            return None
        return max(
            (event.scheduled_for for event in FakeCalendar.events_held), default=None
        )


def config_file(tmp_path: Path, account_currency: str = "USD") -> Path:
    """A config pointing every directory at ``tmp_path``, on a 2,000 balance."""
    path = tmp_path / "config.yaml"
    path.write_text(
        f"data:\n"
        f"  cache_dir: {tmp_path / 'cache'}\n"
        f"  reports_dir: {tmp_path / 'reports'}\n"
        f"  manual_dir: {tmp_path / 'manual'}\n"
        f"  journal_dir: {tmp_path}\n"
        f"risk:\n"
        f"  account_currency: {account_currency}\n"
        f"  account_balance: 2000.0\n",
        encoding="utf-8",
    )
    return path


def stand_in(
    monkeypatch: pytest.MonkeyPatch,
    *,
    engine: PairBias = ENGINE,
    rates: Mapping[str, float] | None = None,
    rate_failure: str | None = None,
    events: Sequence[CalendarEvent] = (LATER,),
    calendar_failure: str | None = None,
) -> dict[str, object]:
    """Replace the clock, the engine's view, the spot rate and the calendar.

    Shared with ``tests/test_limit_checks.py``, whose ticket tests need a size
    to exist before there is a limits block to read.

    Returns:
        What each stand-in is handed during the run, filled in as it happens.

    """
    seen: dict[str, object] = {}
    FakePrices.rates = {} if rates is None else rates
    FakePrices.fail = rate_failure
    FakePrices.seen = seen.setdefault("prices", {})  # type: ignore[assignment]
    FakeCalendar.events_held = events
    FakeCalendar.fail = calendar_failure
    FakeCalendar.seen = seen.setdefault("calendar", {})  # type: ignore[assignment]

    def fake_engine_view(
        config: object, pair: str, run_date: date
    ) -> tuple[PairBias, Mapping[str, CurrencyScore]]:
        seen["engine_pair"] = pair
        seen["engine_date"] = run_date
        return replace(engine, pair=pair, base=pair[:3], quote=pair[3:]), {}

    monkeypatch.setattr("fbe.cli._now", lambda: NOW)
    monkeypatch.setattr("fbe.cli._engine_view", fake_engine_view)
    monkeypatch.setattr("fbe.cli.PricesSource", FakePrices)
    monkeypatch.setattr("fbe.cli.CalendarSource", FakeCalendar)
    return seen


def size(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *args: str,
    engine: PairBias = ENGINE,
    rates: Mapping[str, float] | None = None,
    rate_failure: str | None = None,
    events: Sequence[CalendarEvent] = (LATER,),
    calendar_failure: str | None = None,
    account_currency: str = "USD",
    limits: LimitReport | None = None,
    before: Sequence[str] = (),
) -> tuple[int, str, dict[str, object]]:
    """Run ``fbe size`` with every input replaced, and report what each saw.

    Returns the exit code, the output, and what the stand-ins were handed.
    """
    seen = stand_in(
        monkeypatch,
        engine=engine,
        rates=rates,
        rate_failure=rate_failure,
        events=events,
        calendar_failure=calendar_failure,
    )
    if limits is not None:

        def fake_check_limits(
            open_positions: object, proposed: PositionSize, *rest: object, **kw: object
        ) -> LimitReport:
            seen["limits_balance"] = proposed.account_balance
            return limits

        monkeypatch.setattr("fbe.cli.check_limits", fake_check_limits)

    config_path = config_file(tmp_path, account_currency)
    result = runner.invoke(app, ["--config", str(config_path), *before, "size", *args])
    output = ANSI.sub("", result.output)
    if result.exception is not None and not isinstance(result.exception, SystemExit):
        output = f"{output}\n{result.exception!r}"
    return result.exit_code, output, seen


def report_with(*breached: str) -> LimitReport:
    """A limit report breaching the named limits and clearing the rest."""
    return LimitReport(
        checks=tuple(
            LimitCheck(
                limit,
                LimitStatus.BREACHED if limit in breached else LimitStatus.CLEAR,
                f"{limit} figure for the test",
            )
            for limit in LIMITS
        )
    )


# --- the size itself ---------------------------------------------------------


def test_the_worked_example_sizes_to_the_rounded_lot(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The ticket leads with the realised risk, and carries the intended one."""
    code, output, _ = size(monkeypatch, tmp_path, *EURUSD_SHORT)

    assert code == 0, output
    assert "EURUSD short" in output
    assert "medium" in output.lower()
    assert "26.60" in output
    assert "30.00" in output
    assert "0.07" in output
    assert "7,000" in output
    assert "7,595" in output
    assert "38.0 pips" in output


def test_a_yen_pair_is_priced_through_the_cached_dollar_rate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """JPY to USD is the reciprocal of USDJPY, and the rate used is printed."""
    code, output, seen = size(
        monkeypatch, tmp_path, *USDJPY_SHORT, rates={"USDJPY": 150.0}
    )

    assert code == 0, output
    assert "28.00" in output
    assert "0.06" in output
    assert "6,000" in output
    assert "USDJPY 150" in output
    assert seen["prices"]["pairs"] == ["USDJPY"]  # type: ignore[index]


def test_a_pair_quoted_in_the_account_currency_reads_no_rate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """EURUSD on a dollar account converts by identity, so nothing is fetched."""
    code, output, seen = size(monkeypatch, tmp_path, *EURUSD_SHORT)

    assert code == 0, output
    assert "pairs" not in seen["prices"]  # type: ignore[operator]


def test_the_rate_is_read_fresh_unless_the_run_is_offline(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Section 8 of the risk doc asks for the current rate, not this morning's.

    So the rate is the one read that is not forced to the cache, and
    ``--offline`` still makes it one.
    """
    _, _, online = size(monkeypatch, tmp_path, *USDJPY_SHORT, rates={"USDJPY": 150.0})
    _, _, offline = size(
        monkeypatch,
        tmp_path,
        *USDJPY_SHORT,
        rates={"USDJPY": 150.0},
        before=("--offline",),
    )

    assert online["prices"]["offline"] is False  # type: ignore[index]
    assert offline["prices"]["offline"] is True  # type: ignore[index]


def test_the_engine_view_and_the_calendar_are_read_from_the_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The view and the windows are the ones the trader was looking at."""
    _, _, seen = size(monkeypatch, tmp_path, *EURUSD_SHORT)

    assert seen["engine_pair"] == "EURUSD"
    assert seen["engine_date"] == NOW.date()
    assert seen["calendar"]["offline"] is True  # type: ignore[index]


def test_a_rate_that_cannot_be_read_exits_unusable_and_says_why(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    code, output, _ = size(
        monkeypatch, tmp_path, *USDJPY_SHORT, rate_failure="the cache holds nothing"
    )

    assert code == EXIT_UNUSABLE
    assert "the cache holds nothing" in output
    assert "Lots" not in output


def test_a_rand_account_is_refused_rather_than_priced_at_a_guess(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Nothing supplies a rate into ZAR, and 1.0 is never assumed."""
    code, output, _ = size(
        monkeypatch,
        tmp_path,
        *EURUSD_SHORT,
        account_currency="ZAR",
        rates={"USDJPY": 150.0},
    )

    assert code == EXIT_UNUSABLE
    assert "no rate from USD to ZAR" in output
    assert "Lots" not in output


def test_a_size_below_the_broker_minimum_exits_unusable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A 1,000 pip stop leaves 300 units, below the 0.01 lot minimum.

    The table in ``docs/interfaces.md`` gives this case exit 1: the smallest
    size the broker accepts would break the risk cap.
    """
    code, output, _ = size(
        monkeypatch, tmp_path, "EURUSD", "--entry", "1.0850", "--stop", "1.1850"
    )

    assert code == EXIT_UNUSABLE
    assert "size:below_minimum" in output


# --- direction and conviction --------------------------------------------------


def test_a_trade_against_the_engine_is_sized_and_warned_about(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Long EURUSD while the engine is short: allowed, and printed as such."""
    code, output, _ = size(
        monkeypatch, tmp_path, "EURUSD", "--entry", "1.0850", "--stop", "1.0812"
    )

    assert code == 0, output
    assert "EURUSD long" in output
    assert "against the engine" in output


def test_a_direction_that_contradicts_the_stop_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A long with its stop above the entry is a transposed stop, not a long."""
    code, output, _ = size(monkeypatch, tmp_path, *EURUSD_SHORT, "--direction", "long")

    assert code == USAGE_ERROR
    assert "--direction" in output


def test_a_conviction_override_moves_the_risk_up_the_ladder(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """HIGH is the top of the band: 2% of 2,000 is 40.00 intended.

    40.00 / (38 x 0.0001) is 10,526 units, 0.1052 lots, rounded to 0.10, so
    10,000 x 38 x 0.0001 = 38.00 is at risk.
    """
    code, output, _ = size(monkeypatch, tmp_path, *EURUSD_SHORT, "--conviction", "high")

    assert code == 0, output
    assert "40.00" in output
    assert "38.00" in output


def test_no_conviction_is_no_trade_rather_than_the_band_floor(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`risk_fraction_for` says to branch on NONE before sizing, and this does."""
    flat = replace(ENGINE, direction=Direction.NEUTRAL, conviction=Conviction.NONE)

    code, output, _ = size(monkeypatch, tmp_path, *EURUSD_SHORT, engine=flat)

    assert code == EXIT_UNUSABLE
    assert "no conviction" in output.lower()
    assert "Lots" not in output


def test_an_explicit_risk_sizes_a_pair_the_engine_has_no_view_on(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    flat = replace(ENGINE, direction=Direction.NEUTRAL, conviction=Conviction.NONE)

    code, output, _ = size(
        monkeypatch, tmp_path, *EURUSD_SHORT, "--risk", "0.015", engine=flat
    )

    assert code == 0, output
    assert "26.60" in output


def test_the_balance_override_is_the_one_the_limits_are_checked_against(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    code, output, seen = size(
        monkeypatch,
        tmp_path,
        *EURUSD_SHORT,
        "--balance",
        "4000",
        limits=report_with(),
    )

    assert code == 0, output
    assert seen["limits_balance"] == 4000.0
    assert "60.00" in output


# --- the calendar --------------------------------------------------------------


def test_inside_a_news_window_exits_three_and_names_when_it_reopens(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    code, output, _ = size(monkeypatch, tmp_path, *EURUSD_SHORT, events=(CPI, LATER))

    assert code == EXIT_BLOCKED
    assert "CPI" in output
    assert "13:15 SAST" in output
    assert "--force" in output
    assert "Lots" not in output


def test_force_sizes_inside_a_window_and_says_so(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    code, output, _ = size(
        monkeypatch, tmp_path, *EURUSD_SHORT, "--force", events=(CPI, LATER)
    )

    assert code == 0, output
    assert "26.60" in output
    assert "CPI" in output
    assert "--force" in output


def test_a_clear_calendar_says_clear(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    code, output, _ = size(monkeypatch, tmp_path, *EURUSD_SHORT)

    assert code == 0, output
    assert "Calendar" in output
    assert "clear" in output.lower()


def test_coverage_that_ends_too_soon_is_unknown_and_exits_zero(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#45 criterion 2: the category and the time coverage ends, then exit 0.

    The owner's ruling on #24 fails open for a statistical release, so this is
    the warning path. The ticket still says the calendar was unknown, which is
    #45 criterion 3, so a trader reading it knows to check by hand.
    """
    code, output, _ = size(monkeypatch, tmp_path, *EURUSD_SHORT, events=(EARLIER,))

    assert code == 0, output
    assert "beyond_horizon" in output
    assert "2026-10-12T09:00:00+00:00" in output
    assert "unknown" in output.lower()
    assert "26.60" in output


def test_a_calendar_that_cannot_be_read_is_unknown_and_not_clear(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    code, output, _ = size(
        monkeypatch, tmp_path, *EURUSD_SHORT, calendar_failure="no cached week"
    )

    assert code == 0, output
    assert "fetch_failed" in output
    assert "no cached week" in output
    assert "unknown" in output.lower()


# --- the limits ------------------------------------------------------------------


def test_not_performed_limits_do_not_change_the_exit_code(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """All four read not performed on a live run, and the ticket still sizes."""
    code, output, _ = size(monkeypatch, tmp_path, *EURUSD_SHORT)

    assert code == 0, output
    assert output.lower().count("not performed") == len(LIMITS)


def test_a_breached_limit_exits_three(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#46 Q4: a breach is a guard refusing, not an error."""
    code, output, _ = size(
        monkeypatch, tmp_path, *EURUSD_SHORT, limits=report_with(LIMIT_CONCURRENT)
    )

    assert code == EXIT_BLOCKED
    assert LIMIT_CONCURRENT in output
    assert "breached" in output


@pytest.mark.parametrize("limit", [LIMIT_CONCURRENT, LIMIT_CORRELATED])
def test_force_covers_the_position_count_limits(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, limit: str
) -> None:
    code, output, _ = size(
        monkeypatch, tmp_path, *EURUSD_SHORT, "--force", limits=report_with(limit)
    )

    assert code == 0, output
    assert "breached" in output


@pytest.mark.parametrize("limit", [LIMIT_DAILY_LOSS, LIMIT_DRAWDOWN])
def test_force_does_not_cover_the_money_limits(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, limit: str
) -> None:
    """Daily loss and drawdown are the only rule protecting the account."""
    code, output, _ = size(
        monkeypatch, tmp_path, *EURUSD_SHORT, "--force", limits=report_with(limit)
    )

    assert code == EXIT_BLOCKED
    assert limit in output


# --- the other formats -------------------------------------------------------------


def test_json_carries_the_size_the_calendar_and_every_limit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    code, output, _ = size(
        monkeypatch, tmp_path, *EURUSD_SHORT, "--format", "json", events=(EARLIER,)
    )

    assert code == 0, output
    payload = json.loads(output)
    assert payload["direction"] == "short"
    assert payload["size"]["realised_risk_amount"] == pytest.approx(26.60)
    assert payload["size"]["lots"] == pytest.approx(0.07)
    assert payload["calendar"]["state"] == "unknown"
    assert [check["limit"] for check in payload["limits"]["checks"]] == list(LIMITS)
    assert {check["status"] for check in payload["limits"]["checks"]} == {
        "not performed"
    }


def test_csv_is_one_header_and_one_row(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    code, output, _ = size(monkeypatch, tmp_path, *EURUSD_SHORT, "--format", "csv")

    assert code == 0, output
    rows = list(csv.DictReader(io.StringIO(output)))
    assert len(rows) == 1
    row = rows[0]
    assert float(row["realised_risk_amount"]) == pytest.approx(26.60)
    assert row["calendar"] == "clear"


# --- inputs that are not numbers, and what the engine could not vouch for -----------


@pytest.mark.parametrize("option", ["--balance", "--risk"])
@pytest.mark.parametrize("value", ["nan", "inf"])
def test_an_option_that_is_not_a_finite_number_is_a_usage_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, option: str, value: str
) -> None:
    """The parser accepts both spellings, and a floor of zero stops neither."""
    code, output, _ = size(monkeypatch, tmp_path, *EURUSD_SHORT, option, value)

    assert code == USAGE_ERROR, output
    assert option in output
    assert "Lots" not in output


def test_a_pair_the_engine_marks_not_tradeable_says_so_on_the_ticket(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Thin data behind the view must not print as plain agreement.

    ``cost:unchecked`` rides every row and blocks nothing, so it is left off:
    a line printed on every ticket is a line nobody reads.
    """
    thin = replace(ENGINE, tradeable=False, blockers=("coverage", "cost:unchecked"))

    code, output, _ = size(monkeypatch, tmp_path, *EURUSD_SHORT, engine=thin)

    assert code == 0, output
    assert "engine:not_tradeable: coverage" in output
    assert "cost:unchecked" not in output

    _, as_json, _ = size(
        monkeypatch, tmp_path, *EURUSD_SHORT, "--format", "json", engine=thin
    )
    engine = json.loads(as_json)["engine"]
    assert engine["tradeable"] is False
    assert engine["blockers"] == ["coverage", "cost:unchecked"]

    _, as_csv, _ = size(
        monkeypatch, tmp_path, *EURUSD_SHORT, "--format", "csv", engine=thin
    )
    row = next(csv.DictReader(io.StringIO(as_csv)))
    assert "engine:not_tradeable: coverage" in row["warnings"]


def test_a_tradeable_pair_carries_no_engine_warning(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _, output, _ = size(monkeypatch, tmp_path, *EURUSD_SHORT)

    assert "engine:not_tradeable" not in output


def test_a_global_event_is_named_and_does_not_block(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#227: named on every pair, and standing aside is the owner's judgement."""
    summit = replace(CPI, title="G20 Meetings", currency="GLOBAL")
    monkeypatch.setattr(
        FakeCalendar, "events", lambda self, *args, **kwargs: [summit, LATER]
    )

    code, output, _ = size(monkeypatch, tmp_path, *EURUSD_SHORT, events=(LATER,))

    assert code == 0, output
    assert "event:global" in output
    assert "G20 Meetings" in output


def test_conviction_none_is_not_blamed_on_the_engine(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The engine holds medium here; the trader is the one who said none."""
    code, output, _ = size(monkeypatch, tmp_path, *EURUSD_SHORT, "--conviction", "none")

    assert code == EXIT_UNUSABLE
    assert "--conviction none" in output
    assert "engine has no conviction" not in output


def test_force_on_an_unknown_calendar_still_says_unknown(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#45 criterion 3: the override must not turn unknown into clear."""
    code, output, _ = size(
        monkeypatch, tmp_path, *EURUSD_SHORT, "--force", events=(EARLIER,)
    )

    assert code == 0, output
    assert "unknown, beyond_horizon" in output


def test_the_published_ticket_reproduces(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The example in ``docs/interfaces.md`` is a fixture, not an illustration.

    Compared with whitespace collapsed, because the page wraps long lines and
    the terminal does not, and with the journal path shortened.
    """
    _, output, _ = size(monkeypatch, tmp_path, *EURUSD_SHORT)
    page = INTERFACES.read_text(encoding="utf-8")
    command = "$ fbe size EURUSD --entry 1.0850 --stop 1.0888\n"
    published = page.split(command, 1)[1].split("```", 1)[0]

    printed = output.replace(
        str(tmp_path / "trades.jsonl"), "data/journal/trades.jsonl"
    )
    assert published.split() == printed.split()
