"""Blackout windows around high-impact economic releases.

The trading plan says to avoid trading during high-impact news. That rule is
easy to state and easy to break, because the calendar is long, the release
times are in someone else's timezone, and the temptation to take the setup
anyway arrives exactly when the setup looks best. This module turns the rule
into something checkable.

The guard is a filter, not a forecaster. It has no opinion on which way NFP
will print. It only knows that price around a high-impact release is driven by
positioning and surprise rather than by the fundamental picture the rest of
this engine models, so a bias derived from that picture has no edge in those
minutes.

All datetimes in this module are timezone-aware and UTC. Naive datetimes are
rejected rather than assumed to be UTC or local: a calendar that quietly treats
14:30 South African time as 14:30 UTC misses the NFP window by two hours, which
is the entire window plus change.

A calendar can fail as well as report. `CalendarCoverage` and `coverage_gap`
exist because a bare `Sequence[CalendarEvent]` cannot say whether it was ever
fetched: an empty sequence from a genuinely quiet week and an empty sequence
from a feed that returned "Request Denied" are the same value, and
`docs/decisions/0002-representing-not-known.md` rule 4 requires the two to be
told apart. `is_blacked_out` therefore answers blocked, clear, or unknown, and
`(False, None)` is never returned for a moment the supplied data does not
cover.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from math import isfinite

from fbe.clock import to_sast
from fbe.config import BLACKOUT_IMPACTS, DataConfig
from fbe.types import CalendarEvent
from fbe.universe import G10, GLOBAL, split_pair

__all__ = [
    "HIGH_IMPACT_KEYWORDS",
    "TIGHTEN_BUFFER_R",
    "OpenPositionAction",
    "CoverageGap",
    "CalendarCoverage",
    "coverage_gap",
    "is_high_impact",
    "blackout_windows",
    "is_blacked_out",
    "global_events",
    "DailyCalendar",
    "next_clear_time",
    "action_for_open_position",
]


HIGH_IMPACT_KEYWORDS: Mapping[str, tuple[str, ...]] = {
    "nfp": (
        "non-farm employment change",
        "non-farm payroll",
        "nonfarm payroll",
        "non farm payroll",
        "nfp",
        "average hourly earnings",
        "unemployment rate",
    ),
    "rate_decision": (
        "interest rate decision",
        "rate statement",
        "monetary policy statement",
        "official cash rate",
        "official bank rate",
        "cash rate",
        "policy rate",
        "fomc statement",
        "federal funds rate",
        "main refinancing rate",
        "overnight rate",
        "ecb press conference",
        "boe",
        "boj",
        "snb",
        "rba",
        "rbnz",
        "boc rate",
    ),
    "gdp": (
        "gdp",
        "gross domestic product",
    ),
    "inflation": (
        "cpi",
        "consumer price index",
        "ppi",
        "producer price index",
        "core inflation",
        "inflation rate",
    ),
    "retail_sales": (
        "retail sales",
        "core retail sales",
    ),
    "employment_other": (
        "claimant count",
        "average earnings index",
        "employment change",
        "labour market",
        "labor force survey",
        "jobs report",
    ),
    "trade_balance": (
        "trade balance",
        "current account",
        "goods trade balance",
    ),
    "central_bank_speech": (
        "speaks",
        "speech",
        "press conference",
        "testimony",
        "semi-annual",
        "governor",
        "chair",
        "president",
    ),
    "minutes": (
        "fomc minutes",
        "meeting minutes",
        "monetary policy meeting accounts",
        "policy meeting minutes",
        "account of the monetary policy meeting",
    ),
    "geopolitical": (
        "election",
        "referendum",
        "summit",
        "g7",
        "g20",
        "budget",
        "vote of confidence",
        "tariff",
    ),
}
"""The ten event categories the trading plan names, as matchable keywords.

**This map decides whether to stop trading. Its twin decides what to call an
event.** `fbe.datasources.calendar.AVOID_PATTERNS` tags each row of the
calendar with the plan's class so the report can show it; this one opens a
blackout window. Read that one to answer "what is this release", read this one
to answer "may I trade through it". They are deliberately not merged: a merge
would make the classifier stricter for reasons that have nothing to do with
blackouts (#228).

**The ten keys are the same ten on both sides**, so a report can join a
blackout to a class by name. What a join cannot assume is that a given title
lands under the same key in both: "Unemployment Rate" is `nfp` here, because
these keys carry the wording of the US release that publishes the rate inside
payrolls, and `employment_other` in the classifier, which reads it by subject.
For a British or Chinese unemployment rate the guard's key is the wrong label
on a correct block. Join on the event, not on the key, and
`SIGNED_OFF_DIVERGENCE` in ``tests/test_blackout_windows.py`` pins every row of
the committed capture the two read differently.

This constant exists because feeds mislabel. ForexFactory and its peers assign
impact ratings editorially, and an ECB member's unscheduled remarks or a
mid-cycle CPI revision routinely arrive tagged medium when they move a pair
forty pips in a minute. Matching the title against these keywords catches those
before the impact field does. `BLACKOUT_IMPACTS` is the other half of that OR,
and `is_high_impact` reads it rather than naming a level here.

The keywords are matched case-insensitively as substrings of the event title.
That is deliberately loose, and it will produce false positives: "president"
catches a head of state as well as a central bank president, and "budget"
catches routine fiscal housekeeping. On a small account a false positive costs
one skipped setup and a false negative costs a stop-out on a spike, so the trade
is not close. Tighten a category only after seeing it block something real.

**One release is deliberately absent and it is not an oversight.** US initial
jobless claims, which the feed sends as "Unemployment Claims", prints weekly
every Thursday. Blocking it would open a blackout on all seven dollar pairs one
day in five, permanently, and the plan's employment item is the monthly
payrolls print, which is why `nfp` carries that release's wording and not a
weekly series. The classifier still tags it, so a report showing the class can
carry a claims row without the row being called untradeable. No renderer shows
that class today, so this is what the classifier makes possible rather than
what any page prints. The engine names it, the owner judges it. Ruled on #228,
which is the same division of labour #227 settled for global events.

**That ruling holds only while `BLACKOUT_IMPACTS` is High alone.** The feed
rates this release Medium, so widening the policy to Medium blocks it through
the rating half and brings back the weekly blackout the ruling rejected. Not a
defect in either half, and pinned by a test, but the thing to know before
widening.
"""


TIGHTEN_BUFFER_R: float = 1.0
"""Open profit, in R, at or above which a position may be held into a window.

The threshold has to be a number rather than a judgement, because it is used in
the one place this module tells the owner to close a live trade, and "roughly
1R" resolves differently at 0.5R depending on who is reading it and how the
week has gone.

1.0R is chosen because it is the point at which the position can absorb a full
stop-distance move against it and still be at breakeven. That is the size of
adverse move a high-impact release routinely produces, so it is the buffer that
makes holding a defensible decision rather than a hopeful one. It is a
threshold, not a measurement: revisit it with
`fbe.journal.evaluate_by_guard_action`, which compares closed trades held
through a window against those tightened or flattened for one and against those
no guard saw, and shows what holding has actually cost or saved.

The comparison is inclusive. Exactly 1.0R is TIGHTEN, below it is FLATTEN.
"""


class OpenPositionAction(StrEnum):
    """What to do with a position that is already open as an event approaches.

    Attributes:
        HOLD: No high-impact event on either leg has a window containing the
            decision time. Manage the trade on the chart as normal.
        TIGHTEN: The decision time is inside a window and open profit is at or
            above `TIGHTEN_BUFFER_R`. The position has enough buffer to survive
            a normal spike, so apply the plan's partial-profit or trailing-stop
            rules to reduce what is exposed, without abandoning the trade.
        FLATTEN: The decision time is inside a window and open profit is below
            `TIGHTEN_BUFFER_R`. Not enough buffer. Close it and re-enter after
            the window if the setup survives.

    """

    HOLD = "hold"
    TIGHTEN = "tighten"
    FLATTEN = "flatten"


def _require_aware(moment: datetime, label: str) -> None:
    """Refuse a naive datetime rather than assuming a timezone for it.

    Args:
        moment: The datetime to check.
        label: What it is, for the message. The event's currency and title, or
            the name of the argument.

    Raises:
        ValueError: If ``moment`` carries no timezone.

    Assuming UTC and assuming local time are both wrong and neither is
    detectable afterwards. Reading 14:30 South African time as 14:30 UTC misses
    the payrolls window by two hours, which is the entire window plus change,
    and the comparison that got it wrong still returns a bool.

    """
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise ValueError(
            f"{label} carries a naive datetime ({moment.isoformat()}); the guard "
            "compares moments and will not assume a timezone for one"
        )


def _merge(
    windows: Sequence[tuple[datetime, datetime]],
) -> tuple[tuple[datetime, datetime], ...]:
    """Collapse overlapping or touching intervals into the fewest that cover them.

    Args:
        windows: ``(start, end)`` pairs in any order, already in UTC.

    Returns:
        The same coverage as the fewest ordered, disjoint intervals. Touching
        intervals merge as well as overlapping ones: a window ending exactly
        when the next begins leaves no tradeable instant between them, so
        reporting two would invite a caller to find a gap that is not there.

    `fbe.datasources.calendar` holds the same algorithm for its own per-currency
    mapping. The duplication is deliberate: what is duplicated is interval
    arithmetic rather than a fact about the model, and `docs/data-sources.md`
    rules on this exact edge, that "`CalendarCoverage` lives in the guard, which
    is downstream, and the import edge between the two stays absent in both
    directions". Not `CLAUDE.md`, which rules only that data flows one way, and
    which this package already crosses in the other direction: two pillars
    import `fbe.datasources.registry`.

    """
    merged: list[tuple[datetime, datetime]] = []
    for opens, closes in sorted(windows):
        if merged and opens <= merged[-1][1]:
            previous_open, previous_close = merged[-1]
            merged[-1] = (previous_open, max(previous_close, closes))
        else:
            merged.append((opens, closes))
    return tuple(merged)


def _describe(event: CalendarEvent) -> str:
    """Name an event the way every reason in this module names one.

    Args:
        event: The release being reported.

    Returns:
        ``"<CCY> <title> at <YYYY-MM-DD HH:MM> SAST"``, converted to the
        owner's zone whatever zone the feed carried. That string reaches
        `fbe.types.PairBias.blockers`, the report and the journal, where it
        later explains why an obvious setup was skipped or a working position
        was closed early.

    Raises:
        ValueError: If ``scheduled_for`` is naive. Every caller already checks
            every event's shape before they reach here, so this never fires
            today. It is checked anyway because ``astimezone`` on a naive value
            assumes the *system* zone: a naive 09:00 read on the owner's
            machine would print as "09:00 SAST" for an 11:00 SAST release,
            which is plausible, wrong by two hours, and permanent once it is
            in the journal. Extracting this raised the number of sites that
            can reach it, and a precondition that lives only in a caller is one
            a third caller will not read.

    One function rather than one format string per caller. `is_blacked_out`
    and `action_for_open_position` write the same sentence into the same two
    places, and two copies of it drift: the journal would then hold two shapes
    of the same fact and a later reader could not group them.

    """
    _require_aware(event.scheduled_for, f"{event.currency} {event.title}")
    moment = to_sast(event.scheduled_for)
    return f"{event.currency} {event.title} at {moment:%Y-%m-%d %H:%M %Z}"


def _checked_legs(pair: str) -> tuple[str, str]:
    """Split a pair into legs, refusing one whose legs are not both G10.

    Args:
        pair: The pair as the caller wrote it, in any case. Uppercased before
            splitting, as `fbe.risk.currency_exposure` does, so a hand-typed
            ``eurusd`` from the pre-trade check is answered rather than read as
            a pair with no G10 legs.

    Returns:
        ``(base, quote)``, uppercased. Returned rather than discarded so a
        caller cannot validate one split and then use a second one that was
        derived differently.

    Raises:
        ValueError: If it is not six characters, or either leg is outside
            `fbe.universe.G10`.

    `split_pair` checks length only, so one mistyped character splits as
    cleanly as a real pair and then matches no event. The guard would answer
    that the morning is clear, or that a position may be held, which are both
    the quiet wrong answer this module exists to avoid.

    """
    base, quote = split_pair(pair.upper())
    for leg in (base, quote):
        if leg not in G10:
            raise ValueError(
                f"{pair!r} has a leg {leg!r} that is not a G10 currency. "
                "`split_pair` checks length only, so one mistyped character "
                "splits as cleanly as a real pair and then matches no event, "
                "and this function would answer that the morning is clear. "
                "`fbe.risk.currency_exposure` refuses the same input for the "
                "same reason."
            )
    return base, quote


def is_high_impact(event: CalendarEvent) -> bool:
    """Decide whether an event should be treated as high impact.

    An event qualifies if ``event.impact`` is one of `BLACKOUT_IMPACTS`
    (case-insensitive) OR its title matches any keyword in
    `HIGH_IMPACT_KEYWORDS`. The OR is the point: the feed's rating is a hint,
    not an authority, and the keyword list is the trading plan's own list of
    events to avoid.

    Args:
        event: The calendar event to classify.

    Returns:
        True when the event should generate a blackout window. An impact the
        feed does not send, or the empty string, matches no policy level and
        leaves the decision to the title alone.

    """
    # Read from the policy, not written again. `BLACKOUT_IMPACTS` is the
    # decision and `DEFAULT_MIN_IMPACT` is derived from it for exactly this
    # reason; a literal here was a third copy, and widening the policy to
    # ``Medium`` would have left the source returning medium rows and the
    # classifier tagging them while this went on blocking only High.
    #
    # Folded, not compared. The feed publishes ``"High"`` capitalised, which
    # `fbe.datasources.calendar.IMPACT_LEVELS` records along with the warning
    # that a consumer comparing against the lower-case spelling "would match
    # nothing and report every week as clear". That failure is silent, so the
    # fold is load-bearing rather than tidiness, and both sides fold because
    # the policy is a constant someone may widen in either spelling.
    blocking = {level.casefold() for level in BLACKOUT_IMPACTS}
    if event.impact.strip().casefold() in blocking:
        return True
    folded = event.title.casefold()
    return any(
        keyword in folded
        for keywords in HIGH_IMPACT_KEYWORDS.values()
        for keyword in keywords
    )


def blackout_windows(
    events: Sequence[CalendarEvent],
    config: DataConfig,
) -> Sequence[tuple[datetime, datetime]]:
    """Derive no-trade windows from the high-impact events in a calendar.

    For every event passing `is_high_impact`, produce
    ``(scheduled_for - calendar_blackout_before_min,
    scheduled_for + calendar_blackout_after_min)``, defaulting to 30 minutes
    before and 60 minutes after. Overlapping windows are merged, so a morning
    with CPI at 13:30 and a Fed speaker at 14:00 yields one continuous window
    rather than two that a naive check could fall between.

    The asymmetry is deliberate. Thirty minutes before a release is enough to
    cover the pre-positioning drift and the liquidity thinning that precedes it.
    Sixty minutes after is longer because the first move is frequently wrong.
    Price spikes on the headline number, then reverses as the detail is read,
    the revisions are noticed, and the algorithmic flow unwinds. A trader
    entering on the spike is entering at the worst price of the hour, in the
    direction that is about to fail. Standing aside through the reversal, not
    just through the release, is the whole point of the rule.

    Windows are not per-currency here. Filtering to the pair being traded is
    `is_blacked_out`'s job; this function reports the calendar's shape.

    `CalendarSource.blackout_windows` carries the same name and the same
    interval arithmetic and differs on what goes into it: it windows every
    event it is handed, while this one windows only the events passing
    `is_high_impact`. That is right for each. The source reads a feed and has
    no standing to decide which releases the plan avoids; the guard is where
    that decision lives. The consequence is the part worth writing down: the
    source's mapping holds windows around minor releases too, so a caller
    reading it instead of this function inherits no filter and owes one.

    Args:
        events: Calendar events, in any order, from any source. Events with
            naive ``scheduled_for`` values are rejected.
        config: Supplies the before and after minute counts.

    Returns:
        Merged, sorted, non-overlapping ``(start, end)`` windows in UTC.

    Raises:
        ValueError: If any event carries a naive ``scheduled_for``.

    """
    # Materialised once, because this reads ``events`` twice. The annotation
    # says `Sequence`, so a typed caller cannot pass a generator, and an
    # untyped one would have the second pass see an exhausted iterator: every
    # window silently absent from a calendar full of releases.
    events = tuple(events)

    # Every event, before any is filtered out. A feed sending naive times is
    # broken in a way that reaches a qualifying event on the next run, so the
    # refusal is not conditional on this run's events happening to be quiet.
    for event in events:
        _require_aware(event.scheduled_for, f"{event.currency} {event.title}")

    # Refused here rather than in `Config.validate`, which covers no
    # `DataConfig` field, because this is the consumer that cannot tell. A
    # negative count inverts the window, so ``opens <= when <= closes`` is
    # false at every instant and the guard reports every moment clear,
    # payrolls included, on a sign typo in one config line. Zero on both
    # collapses it to a single instant, which is the same answer reached a
    # different way.
    if (
        config.calendar_blackout_before_min < 0
        or config.calendar_blackout_after_min < 0
    ):
        raise ValueError(
            "blackout minutes must not be negative; got "
            f"{config.calendar_blackout_before_min} before and "
            f"{config.calendar_blackout_after_min} after, which inverts every "
            "window and would report every moment as clear"
        )
    if (
        config.calendar_blackout_before_min == 0
        and config.calendar_blackout_after_min == 0
    ):
        raise ValueError(
            "both blackout minute counts are zero, so every window is a "
            "single instant and the guard can only block an entry timed to "
            "the release's exact second. Widen one, or take the guard out of "
            "the run deliberately rather than by configuring it to nothing."
        )

    before = timedelta(minutes=config.calendar_blackout_before_min)
    after = timedelta(minutes=config.calendar_blackout_after_min)
    spans = [
        (
            event.scheduled_for.astimezone(UTC) - before,
            event.scheduled_for.astimezone(UTC) + after,
        )
        for event in events
        if is_high_impact(event)
    ]
    return _merge(spans)


class CoverageGap(StrEnum):
    """Why `CalendarCoverage` cannot vouch for the moment it was asked about.

    Three answers rather than one, because each calls for a different response
    from the trader, not just a different word on the page.

    Attributes:
        FETCH_FAILED: The most recent fetch attempt errored and there is no
            cached week to fall back on. Nothing to reason from at all; check
            the calendar by hand before trading either leg.
        STALE_CACHE: The most recent fetch attempt errored, but an earlier
            successful fetch's coverage is being reused. The data is probably
            still accurate, since a scheduled release rarely moves once
            published, and it mainly needs a refresh when one becomes
            convenient rather than an immediate manual check.
        BEYOND_HORIZON: The most recent fetch succeeded and its coverage still
            ends before the moment asked about. Not a fault: the feed
            (`docs/data-sources.md`) publishes one week at a time by design, so
            every Friday run is beyond horizon for the following Monday until
            it is refetched. No amount of retrying helps; only time does.

            One state lands here that the sentence above does not describe: a
            fetch reporting success with no horizon at all, which nothing
            should build. `coverage_gap` files it here rather than inventing a
            fourth category or treating an absent horizon as one that reaches
            every moment. Retrying does help in that case, so the reason says
            so instead of naming a time.

    """

    FETCH_FAILED = "fetch_failed"
    STALE_CACHE = "stale_cache"
    BEYOND_HORIZON = "beyond_horizon"


@dataclass(frozen=True, slots=True)
class CalendarCoverage:
    """The calendar handed to the guard, with its own honesty attached.

    Replaces a bare `Sequence[CalendarEvent]` everywhere the guard has to
    decide whether a moment is covered. An empty sequence cannot say which of
    two very different situations produced it: `docs/data-sources.md` records
    both a genuinely quiet week with nothing scheduled, and an export that hit
    the publisher's rate limit and came back as a "Request Denied" page, which
    the parser is required to treat as an error rather than as an empty week.
    `events` alone gives `is_blacked_out` no way to tell those apart, which is
    exactly the defect issue #43 removes.

    Attributes:
        events: Whatever the source produced. Meaningful only when `fetch_ok`
            is `True`. A failed fetch should carry an empty tuple here, and a
            caller must check `fetch_ok` before reading `events`, not after,
            or a failure sitting on top of a stale cache reads as an empty
            week rather than as a fetch that failed.
        covers_through: The latest moment, in UTC, that this data can vouch
            for. A currency with no matching event before this time is
            genuinely clear up to it. `None` means there is no usable coverage
            at all: the state after a first-ever fetch fails with no cached
            week underneath it.
        fetch_ok: Whether the most recent fetch attempt for this run
            succeeded. Defaults to `True` so a caller that never touches this
            field, because its source never fails, does not accidentally claim
            a failure it did not have.
        fetch_error: Why the fetch failed, carried through to the report and
            the journal. `None` when `fetch_ok` is `True`.

    """

    events: Sequence[CalendarEvent]
    covers_through: datetime | None
    fetch_ok: bool = True
    fetch_error: str | None = None


def coverage_gap(
    calendar: CalendarCoverage,
    when: datetime,
) -> tuple[CoverageGap, str] | None:
    """Say why `calendar` cannot vouch for `when`, or that it can.

    `is_blacked_out` runs this before it looks at a single event, on each leg,
    because a blocked or clear answer is only honest once the data is known to
    reach `when` at all. Any future function in this module that decides
    blocked-or-clear should run this first too, rather than re-deriving the
    same three categories a second way.

    Args:
        calendar: The coverage supplied to the guard.
        when: The moment being checked, timezone-aware UTC.

    Returns:
        `None` when `calendar.fetch_ok` is `True` **and**
        `calendar.covers_through` is at or after `when`, which together are the
        only condition under which BLOCKED or CLEAR is an honest answer for it.
        The ``fetch_ok`` half was missing from this sentence while the bullets
        below carried it, so the two disagreed about a failed fetch whose cache
        still reaches ``when``. The bullets are right, and
        `CalendarCoverage.events` says why: its events are meaningful only when
        the fetch succeeded, so a clear answer read off them is a failure
        wearing a quiet week's clothes.

        Otherwise a `(CoverageGap, reason)` pair. Every reason names a concrete
        time or error rather than only the category, so it can be shown on the
        report rather than the trader having to look the category up. The one
        exception is the success-with-no-horizon state described on
        `CoverageGap.BEYOND_HORIZON`, where there is no time to name:

            `CoverageGap.FETCH_FAILED`: `calendar.fetch_ok` is `False` and
            `calendar.covers_through` is `None`.

            `CoverageGap.STALE_CACHE`: `calendar.fetch_ok` is `False` and
            `calendar.covers_through` is not `None`, naming the time that
            older coverage ends.

            `CoverageGap.BEYOND_HORIZON`: `calendar.fetch_ok` is `True` but
            `calendar.covers_through` is still short of `when`, naming the
            time the fresh coverage ends. The Friday-cache-queried-for-Monday
            case is this one.

    Raises:
        ValueError: If `when` is naive.

    """
    _require_aware(when, "when")

    # The fetch is judged before the horizon, and that order is the point.
    # `CalendarCoverage.events` is documented as meaningful only when
    # ``fetch_ok`` is true, and a caller must read ``fetch_ok`` "before reading
    # ``events``, not after, or a failure sitting on top of a stale cache reads
    # as an empty week rather than as a fetch that failed". So a failed fetch is
    # a gap whatever its cached horizon says, and the horizon only chooses which
    # of the two failure categories it is.
    if not calendar.fetch_ok:
        if calendar.covers_through is None:
            return (
                CoverageGap.FETCH_FAILED,
                calendar.fetch_error or "the calendar fetch failed and gave no reason",
            )
        return (
            CoverageGap.STALE_CACHE,
            f"cached through {calendar.covers_through.isoformat()}",
        )

    if calendar.covers_through is not None:
        _require_aware(calendar.covers_through, "covers_through")

    if calendar.covers_through is None:
        # A fetch that reports success with no horizon at all. Nothing should
        # build this, and it is a gap rather than a crash: the alternative is
        # treating an absent horizon as one that reaches every moment, which is
        # the quiet answer this function exists to refuse.
        return (
            CoverageGap.BEYOND_HORIZON,
            "the fetch reported success with no coverage at all, so there is "
            "no horizon to compare against; a refetch is worth trying",
        )

    if calendar.covers_through < when:
        return (
            CoverageGap.BEYOND_HORIZON,
            f"covers through {calendar.covers_through.isoformat()}",
        )
    return None


def is_blacked_out(
    pair: str,
    when: datetime,
    calendar: CalendarCoverage,
    config: DataConfig,
) -> tuple[bool | None, str | None]:
    """Whether a NEW entry in ``pair`` is blocked at ``when``, clear, or unknown.

    Three answers, and ``(False, None)`` must never stand in for the third.
    Before `CalendarCoverage` existed, this function took a bare
    ``Sequence[CalendarEvent]`` and returned ``(False, None)`` whenever nothing
    in it covered ``when``, which a genuinely clear calendar, a failed fetch
    and a stale Friday cache all produce identically. ``calendar`` is what
    makes the difference visible: `coverage_gap` is checked against ``when``
    on both legs before a single event is inspected, because a blocked or
    clear answer is only honest once the data is known to reach that far.

    A pair is blocked when EITHER leg has a high-impact event whose window
    contains ``when``. Both legs matter because a currency pair is a ratio and
    either side of it can move. Eurozone CPI moves EURUSD whatever the dollar is
    doing; the euro leg is half the price. Checking only the quote currency,
    which is the easy mistake because the quote currency carries the pip, would
    leave every EUR, GBP, AUD and NZD release unguarded on the dollar pairs the
    plan actually trades.

    The returned reason should name the event, its currency and its scheduled
    time, so the shortlist can show "EURUSD blocked: EUR CPI at 11:00 SAST"
    rather than a bare flag. That string ends up in ``PairBias.blockers`` and in
    the journal, where it later explains why an obvious setup was skipped.

    This function answers the ENTRY question only. See `action_for_open_position`
    for a position that is already on.

    Args:
        pair: Six-character pair, e.g. ``"EURUSD"``.
        when: Proposed entry time, timezone-aware UTC.
        calendar: The coverage available for both legs. `coverage_gap` decides
            per leg whether it reaches ``when`` at all before this function
            considers a single event on either one.
        config: Supplies the blackout minutes.

    Returns:
        ``(True, reason)`` when blocked. ``(False, None)`` when the data
        covers ``when`` for both legs and neither carries a qualifying event:
        genuinely clear, and the only outcome the pre-trade checklist's news
        box may be ticked on. ``(None, reason)`` when `coverage_gap` reports a
        gap on either leg: the guard could not determine an answer, ``reason``
        names why using `CoverageGap`'s categories, and this must not be read
        as clear.

    Raises:
        ValueError: If ``pair`` is not six characters or carries a leg that is
            not a G10 currency, if any event in ``calendar`` has a naive
            ``scheduled_for``, or if ``when`` or ``calendar.covers_through`` is
            naive. The last comes from the `coverage_gap` call this makes
            before it reads a single event.

    Three limits of the answer, stated because a caller cannot see them.

    **A window opens before its event.** It opens
    ``calendar_blackout_before_min`` ahead, so a release scheduled just past
    ``calendar.covers_through`` has a window reaching back inside the covered
    span. This function compares the coverage against ``when`` alone, so such a
    release is invisible to it and the answer can be ``(False, None)`` for a
    moment a wider payload would have shown as blocked. The exposure is narrow,
    because `CalendarSource.horizon` is drawn from the events actually present
    rather than from the calendar week, so the unseen releases are next week's.
    Widening the comparison would mark the last half hour of every payload
    unknown, including moments that are genuinely answerable, so the fix belongs
    to the ``covers_through`` contract rather than to this function.

    **A global event never blocks a pair.** An event whose currency is
    ``GLOBAL``, which is how `fbe.datasources.calendar` records the feed's
    "All" country, matches neither leg. A global event never blocks a pair. It
    is named on every pair as `event:global`, and whether to stand aside for it
    is the owner's judgement. `global_events` answers that separate question,
    and is what makes `HIGH_IMPACT_KEYWORDS["geopolitical"]` reachable: a G20
    or BRICS summit arrives global rather than attributed to a currency. Ruled
    on #227, because the plan's item 10 stays a human judgement
    (``docs/data-sources.md``).

    **The reason names the first blocking event, not the nearest.** First in
    ``calendar.events`` order, base leg before quote. The string reaches
    ``PairBias.blockers`` and the journal, so a row can name the euro release
    when the payrolls print thirty minutes later is the one that kept the
    window shut.

    **Containment is inclusive at both ends.** ``opens <= when <= closes``, so
    an entry timed to the exact instant a window closes is blocked. The
    selection window in `CalendarSource.events` is half-open at the top,
    ``start <= event.scheduled_for < end``, so the two conventions differ by one
    instant. Both are right for their own job: a selection window that is asked
    for repeatedly needs the open end so consecutive runs do not return one
    event twice, while a no-trade window is safer closed than open. The
    difference is recorded here because the two read alike and neither side
    says so.

    """
    base, quote = _checked_legs(pair)

    # Every event's shape, before the coverage question. A naive time is a
    # broken feed rather than a fact about this pair, so the refusal is not
    # conditional on the event happening to sit on a leg of it.
    for event in calendar.events:
        _require_aware(event.scheduled_for, f"{event.currency} {event.title}")

    # No naive check of ``when`` here. `coverage_gap` makes it, and it is the
    # first thing this function calls for every pair, so a second check would
    # be a line no test could distinguish from its absence. The ordering that
    # makes it reachable is itself pinned, by
    # ``test_the_coverage_check_runs_before_any_event_is_inspected``.

    # One call, before a single event is read. `coverage_gap` takes no
    # currency, so it answers for the whole calendar rather than per leg, and
    # the calendar handed over is one payload covering both. An earlier version
    # of this ran the identical call once per leg to look like the per-leg check
    # the criterion asks for, which is a loop whose second iteration cannot
    # differ from its first. If coverage ever becomes per-currency its signature
    # changes and this line changes with it.
    gap = coverage_gap(calendar, when)
    if gap is not None:
        category, reason = gap
        return None, f"{category.value}: {reason}"

    for leg in (base, quote):
        for event in calendar.events:
            if event.currency != leg:
                continue
            # No `is_high_impact` filter here. `blackout_windows` applies it and
            # returns nothing for an event that does not qualify, so the loop
            # below simply does not run. A second filter would be a line no test
            # could distinguish from its absence, and two places deciding what
            # qualifies is how the two drift apart.
            # This event's own window rather than the merged set. Merging is for
            # display: a merged window contains ``when`` exactly when one of the
            # windows it was built from does, and only the individual event can
            # say which release to name in the reason.
            for opens, closes in blackout_windows([event], config):
                if opens <= when <= closes:
                    return True, _describe(event)
    return False, None


def global_events(
    when: datetime,
    calendar: CalendarCoverage,
    config: DataConfig,
) -> tuple[str, ...]:
    """Name the high-impact global events whose window contains ``when``.

    A global event never blocks a pair: `is_blacked_out` matches events by leg
    and ``GLOBAL`` is neither leg of any pair. This answers the other half of
    the ruling on #227, which is that such an event is still named, so a G20
    or BRICS summit reaches the trader as ``event:global`` on every pair rather
    than vanishing. Standing aside for it is the owner's judgement, because the
    plan's item 10 is a judgement the feed covers too thinly to enforce.

    The same qualification and the same windows as a leg event:
    `blackout_windows` applies `is_high_impact`, so the keyword half of that
    test, `HIGH_IMPACT_KEYWORDS["geopolitical"]`, is what qualifies a summit
    the feed itself rates low.

    Args:
        when: The moment being asked about, timezone-aware UTC.
        calendar: The coverage the leg check reads. Coverage is not checked
            here: when it does not reach ``when``, `is_blacked_out` already
            answers unknown for every pair, and that marker is the one a reader
            needs.
        config: Supplies the blackout minutes.

    Returns:
        One reason per qualifying global event, in ``calendar.events`` order,
        each in the leg reason's shape: ``"GLOBAL <title> at <date> <time>
        UTC"``. Empty when none is in window. Never a block: nothing returned
        here makes a pair untradeable.

    Raises:
        ValueError: If ``when`` or a global event's ``scheduled_for`` is naive.

    """
    _require_aware(when, "when")
    named: list[str] = []
    for event in calendar.events:
        if event.currency != GLOBAL:
            continue
        _require_aware(event.scheduled_for, f"{event.currency} {event.title}")
        for opens, closes in blackout_windows([event], config):
            if opens <= when <= closes:
                named.append(_describe(event))
                break
    return tuple(named)


@dataclass(frozen=True, slots=True)
class DailyCalendar:
    """The week's calendar, answering a morning run's per-day questions.

    `fbe.bias.apply_filters` takes a guard and a window lister keyed by
    currency and date, while every other function here answers for a pair at
    a moment. This is the bridge, and it carries the owner's rule from the
    review of #334: there is news on most days, so a morning run must not block
    a pair because a release is due later that day. A leg's release is listed
    as a window and never blocks here. Blocking belongs to the entry moment,
    where `is_blacked_out` answers for the time a trade is actually placed
    (#336).

    `fbe.bias` never imports this module, and this class does not import it
    either: the two methods have the shapes `fbe.bias.CalendarGuard` and
    `fbe.bias.CalendarWindows` describe, and the caller wires them together.

    Attributes:
        calendar: The fetched week, or a failed fetch, as `CalendarCoverage`.
        config: Supplies the blackout minutes.
        asked_at: When the run asks, timezone-aware. The calendar must cover
            this moment, or the start of the day asked about if that is later,
            for the day to be answered at all.

    Why the run's moment and not the end of the day. `CalendarSource.horizon`
    is the last release the feed's week holds, so on the week's last day of
    releases the coverage ends partway through it, every week. Requiring the
    whole day would mark every pair unknown every Friday, and a warning that
    fires weekly is one the owner learns to skip. What the coverage check has
    to catch is a failed fetch or a cache from an earlier week, and both fail
    at the run's moment. A release later than the week's last one is one the
    feed has not published, which no reading of the feed could show.

    """

    calendar: CalendarCoverage
    config: DataConfig
    asked_at: datetime

    def _day(self, on: date) -> tuple[datetime, datetime]:
        start = datetime(on.year, on.month, on.day, tzinfo=UTC)
        return start, start + timedelta(days=1)

    def _gap(self, on: date) -> str | None:
        """Why the calendar cannot answer for ``on``, or ``None``.

        Judged at `asked_at`, or the start of ``on`` when that is later, for
        the reason the class docstring gives.
        """
        start, _ = self._day(on)
        gap = coverage_gap(self.calendar, max(self.asked_at, start))
        if gap is None:
            return None
        category, detail = gap
        return f"{category.value}: {detail}"

    def _touching(
        self, currency: str, on: date
    ) -> list[tuple[CalendarEvent, datetime, datetime]]:
        start, end = self._day(on)
        found: list[tuple[CalendarEvent, datetime, datetime]] = []
        for event in self.calendar.events:
            if event.currency != currency:
                continue
            _require_aware(event.scheduled_for, f"{event.currency} {event.title}")
            # `blackout_windows` applies `is_high_impact`, so a release that does
            # not qualify yields no window here and is not listed.
            for opens, closes in blackout_windows([event], self.config):
                if opens < end and closes >= start:
                    found.append((event, opens, closes))
        return found

    def guard(self, currency: str, on: date) -> tuple[tuple[str, ...], str | None]:
        """Answer `fbe.bias.CalendarGuard`'s question for one currency and day.

        Args:
            currency: An ISO code, or ``GLOBAL`` for the feed's "All" rows.
            on: The run's date, read as a UTC day.

        Returns:
            ``((), reason)`` when the calendar cannot answer, a failed fetch or
            a cache that does not reach the run's moment, so every pair carries
            ``event:unknown`` and none reads as clear.
            Otherwise ``((), None)`` for a currency, because a leg's release
            never blocks a morning run, and for ``GLOBAL`` the global events
            whose window touches the day, each named, which `apply_filters`
            records as the non-blocking ``event:global``.

        """
        reason = self._gap(on)
        if reason is not None:
            return (), reason
        if currency != GLOBAL:
            return (), None
        return tuple(
            _describe(event) for event, _, _ in self._touching(GLOBAL, on)
        ), None

    def windows(self, currency: str, on: date) -> tuple[str, ...]:
        """List one currency's no-entry windows touching ``on``.

        Args:
            currency: An ISO code.
            on: The run's date, read as a UTC day.

        Returns:
            One note per qualifying release whose window touches the day, in
            calendar order, as ``"<CCY> <title> at <date> <time> SAST, no
            entries HH:MM to HH:MM SAST"``. Empty when the calendar cannot
            answer: `guard` reports that, and listing nothing is then not a
            claim that the day is quiet.

        """
        if self._gap(on) is not None:
            return ()
        return tuple(
            f"{_describe(event)}, no entries {to_sast(opens):%H:%M} to "
            f"{to_sast(closes):%H:%M %Z}"
            for event, opens, closes in self._touching(currency, on)
        )

    def events_on(self, on: date) -> tuple[CalendarEvent, ...]:
        """List the qualifying releases whose window touches ``on``.

        Args:
            on: The run's date, read as a UTC day.

        Returns:
            Every G10 and ``GLOBAL`` release that `is_high_impact` qualifies and
            whose window touches the day, in calendar order. Empty when the
            calendar cannot answer.

        """
        if self._gap(on) is not None:
            return ()
        seen: list[CalendarEvent] = []
        for currency in (*G10, GLOBAL):
            for event, _, _ in self._touching(currency, on):
                if event not in seen:
                    seen.append(event)
        return tuple(sorted(seen, key=lambda event: event.scheduled_for))


def next_clear_time(
    pair: str,
    calendar: CalendarCoverage,
    config: DataConfig,
    after: datetime | None = None,
) -> datetime | None:
    """Earliest time from ``after`` at which ``pair`` is not blacked out.

    Walk the merged windows affecting either leg of ``pair`` in order. If
    ``after`` falls outside all of them, it is already clear and is returned
    unchanged. Otherwise return the end of the window it falls in, advancing
    through any windows that butt up against it so the answer is genuinely clear
    rather than clear for four minutes.

    Populates ``TradeIdea.blackout_until``, which is what turns a blocked pair
    from "not today" into "check again at 15:00".

    Args:
        pair: Six-character pair.
        calendar: The coverage available. Only events on either leg are
            considered: a global event is named by `global_events` and never
            shuts a pair (#227).
        config: Supplies the blackout minutes.
        after: Start the search here. Defaults to the current UTC time.

    Returns:
        The clear time in UTC, or ``None`` when the supplied calendar does not
        extend far enough to find one. ``None`` means unknown, not clear, and
        must not be treated as permission to trade. Containment is inclusive at
        both ends, as in `is_blacked_out`, so a moment exactly at a window's
        close answers with that moment.

    Raises:
        ValueError: If ``after`` is naive, ``pair`` is malformed, or an event
            carries a naive ``scheduled_for``.

    This function's ``None`` and `is_blacked_out`'s ``(None, reason)`` describe
    the same gap in the same way: both come from `coverage_gap`, so a caller
    wanting the reason reads that function, and this ``None`` is never a second
    opinion about it. Ruled on #199, reading B, which is why this takes a
    `CalendarCoverage` rather than a bare sequence.

    It is ``None`` in two cases. The data does not reach ``after``, which is
    `coverage_gap`'s answer at that moment. Or ``after`` is inside a run whose
    end the data cannot vouch for: a release scheduled up to
    ``calendar_blackout_before_min`` after the run closes would open a window
    touching it and extend the run, so coverage must reach that far past the
    close for the close to be the answer. Coverage that stops short of it is
    the "does not extend far enough" of the return above.

    """
    base, quote = _checked_legs(pair)
    moment = datetime.now(UTC) if after is None else after
    events = tuple(calendar.events)
    for event in events:
        _require_aware(event.scheduled_for, f"{event.currency} {event.title}")
    # `coverage_gap` makes the naive check of ``moment``, first, as it does
    # for `is_blacked_out`.
    if coverage_gap(calendar, moment) is not None:
        return None
    moment = moment.astimezone(UTC)
    legs = [event for event in events if event.currency in (base, quote)]
    # Already merged, touching windows included, so a run ends where it ends.
    for opens, closes in blackout_windows(legs, config):
        if opens <= moment <= closes:
            reach = closes + timedelta(minutes=config.calendar_blackout_before_min)
            if coverage_gap(calendar, reach) is not None:
                return None
            return closes
    return moment


def action_for_open_position(
    pair: str,
    when: datetime,
    calendar: CalendarCoverage,
    config: DataConfig,
    unrealised_r: float = 0.0,
) -> tuple[OpenPositionAction | None, str | None]:
    """Decide what to do with an open position in ``pair`` as ``when`` nears.

    Holding through an event and entering into one are different decisions and
    the guard must not conflate them. Entering is free to decline: the setup
    either survives the window or it does not, and skipping it costs nothing but
    a missed trade. Exiting is not free. Closing a position to dodge a release
    pays the spread twice, abandons a stop that was placed on structure, and
    surrenders the trade's remaining expectancy on the strength of an event that
    might not touch it. A rule that flattens every position before every
    high-impact print will bleed the account through costs alone.

    So the guard distinguishes them, and the distinction is buffer, measured
    against `TIGHTEN_BUFFER_R`. The rule has exactly two branches inside a
    window and no gap between them:

        * ``unrealised_r >= TIGHTEN_BUFFER_R`` returns TIGHTEN. The position can
          absorb a full stop-distance spike and still be at breakeven, so manage
          it with the plan's own tools: take partial profit at the nearest
          support or resistance, or pull the trailing stop in.
        * ``unrealised_r < TIGHTEN_BUFFER_R`` returns FLATTEN. That includes a
          position in modest profit, not only one at or below breakeven. A trade
          up 0.5R with a rate decision ten minutes out has less than half a stop
          of cover, and a spike through a structural stop is exactly the loss
          the plan's news rule exists to prevent.

    This also connects to the plan's time-based exit. A trade that has stalled
    and is drifting toward a scheduled release is not a trade waiting for its
    thesis, it is a trade waiting for a coin flip. The stall and the approaching
    event are the same signal, and the plan already says to close a stalled
    trade before its time expires.

    Three limits come with the answer, stated here because a reader holding
    ``(HOLD, None)`` cannot see all of them in the value.

    **A failed fetch is not a quiet morning.** This takes a `CalendarCoverage`
    and runs `coverage_gap` first, as `is_blacked_out` does, so a scrape that
    failed or data that does not reach ``when`` answers ``(None, reason)``
    rather than HOLD. Before #199 it took a bare sequence of events, and an
    empty one from a failed scrape and a genuinely quiet morning both returned
    ``(HOLD, None)``, which `docs/decisions/0002-representing-not-known.md`
    forbids: it declines to choose fail-open or fail-closed, and requires the
    two cases to be tellable apart. They now are. What to do with an unknown
    answer stays the trader's call, the same as for an entry.

    **A global event never acts.** An event whose currency is ``GLOBAL``,
    which is how `fbe.datasources.calendar` records the feed's "All" country,
    matches neither leg, exactly as in `is_blacked_out`. A G20 summit inside
    the window leaves a position up 0.1R on HOLD. The summit is named by
    `global_events` instead, and acting on it is the owner's judgement (#227).

    **The reason names the first event in range, not the nearest.** Base leg
    before quote, and within a leg first in ``events`` order. The action is the
    same whichever of them is named, so this decides only which release the
    journal shows, and it is fixed rather than left to the order the caller
    happened to pass.

    Args:
        pair: Six-character pair the position is in.
        when: Time of the decision, timezone-aware UTC. Normally now, or the
            moment the next window opens.
        calendar: The coverage available. `coverage_gap` decides whether it
            reaches ``when`` before a single event on either leg is read.
        config: Supplies the blackout minutes.
        unrealised_r: Open profit in R multiples, positive for profit, measured
            against the position's ``realised_risk_amount`` so it matches what
            the journal will later record. Defaults to 0.0, which falls below
            `TIGHTEN_BUFFER_R`, so a caller that does not track open profit is
            answered FLATTEN. Pass the figure rather than relying on that: the
            default is conservative in one direction only, and a position
            actually up 2.0R whose caller omitted the argument is told to
            close, which is the cost the paragraphs above say this function
            exists to avoid. 0.0 is also a reading a live position genuinely
            holds, so it cannot double as a marker for "not tracked" under
            `docs/decisions/0002-representing-not-known.md` rule 1.

    Returns:
        ``(action, reason)``. The reason names the event whenever one is in
        range, in the shape `is_blacked_out` uses, so an early exit can be
        explained later from the same string. It is ``None`` for
        `OpenPositionAction.HOLD`, which now means the calendar was read and
        is clear. ``(None, reason)`` is the third answer: the guard could not
        tell, and ``reason`` names why in `CoverageGap`'s categories, the shape
        `is_blacked_out` returns for the same gap.
        The action itself is recorded on the trade as
        `fbe.journal.TradeRecord.guard_action`, beside rather than inside
        ``exit_reason``, and `fbe.journal.evaluate_by_guard_action` groups on
        it, which is the comparison `TIGHTEN_BUFFER_R` asks for.

    Raises:
        ValueError: If ``when`` is naive, ``pair`` is malformed, an event
            carries a naive ``scheduled_for``, or ``unrealised_r`` is not
            finite. The last of those is not a fact about the trade either: a
            NaN fails every comparison, so it would fall past the buffer test
            into FLATTEN and read as a decision to close a live position when
            it is the absence of one. `fbe.risk.position_size` refuses a
            non-finite ``risk_fraction`` for the same reason.

    Note:
        This is advisory. It never sends an order. The owner executes, which
        keeps the decision where the plan puts it and keeps this module honest
        about being a filter rather than a trading system.

    """
    base, quote = _checked_legs(pair)
    _require_aware(when, "when")
    if not isfinite(unrealised_r):
        raise ValueError(
            f"unrealised_r must be finite, got {unrealised_r!r}. A NaN fails "
            "every comparison, so it would fall through to FLATTEN and read as "
            "an instruction to close a live position that the guard reached by "
            "refusing to answer rather than by deciding."
        )

    # Materialised before it is read, as `blackout_windows` does and for the
    # same reason: this function walks the events once per leg after walking
    # them once for shape, and a generator would leave the later passes empty.
    # The answer would be HOLD on a morning holding two high-impact releases.
    events = tuple(calendar.events)
    # Every event's shape, before any of them is matched against a leg. A naive
    # time is a broken feed rather than a fact about this pair, the same
    # ordering `is_blacked_out` uses and for the same reason.
    for event in events:
        _require_aware(event.scheduled_for, f"{event.currency} {event.title}")
    # Then whether the data can answer at all, before a single leg is read, so
    # a failed scrape is never mistaken for a quiet morning (#199).
    gap = coverage_gap(calendar, when)
    if gap is not None:
        category, detail = gap
        return None, f"{category.value}: {detail}"
    for leg in (base, quote):
        for event in events:
            if event.currency != leg:
                continue
            # This event's own window rather than the merged set, as
            # `is_blacked_out` does: a merged window contains ``when`` exactly
            # when one of its parts does, and only the individual event can say
            # which release to name.
            for opens, closes in blackout_windows([event], config):
                if opens <= when <= closes:
                    reason = _describe(event)
                    # Read from the module global at call time rather than
                    # captured, so moving the threshold moves this decision.
                    if unrealised_r >= TIGHTEN_BUFFER_R:
                        return OpenPositionAction.TIGHTEN, reason
                    return OpenPositionAction.FLATTEN, reason

    # Nothing in range, on data `coverage_gap` has already vouched for.
    return OpenPositionAction.HOLD, None
