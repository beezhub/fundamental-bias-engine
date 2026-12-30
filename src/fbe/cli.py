r"""Command line surface for the fundamental bias engine.

The commands are organised around the daily routine in the trading plan rather
than around the internals of the engine. Whatever the plan asks for at a given
point in the day should be one command, and work that belongs to different
parts of the day should not be bundled into the same command.

The daily sequence, mapped to the routine in ``docs/reference/``:

1. Morning routine, news and calendar review::

       fbe refresh
       fbe calendar --hours 24

   ``refresh`` pulls the day's data into the cache once so every later command
   reads the same snapshot. ``calendar`` turns the plan's "avoid trading during
   high-impact news" rule into concrete blackout windows with clock times.

2. Pre-market analysis::

       fbe score --pillars
       fbe bias --majors --min-conviction medium --tradeable-only
       fbe report
       fbe dashboard

   ``score`` and ``bias`` are the directional layer. ``report`` writes the
   durable record of the call. ``dashboard`` puts the same content on the phone
   for the hours away from the desk.

3. Trading session, at the moment of entry::

       fbe calendar --pair EURUSD --hours 4
       fbe size EURUSD --entry 1.0850 --stop 1.0812

   The entry itself comes from the trader's trendline and channel rules. The
   engine only says which way to lean, whether the window is clear, and how many
   units the 1-2% risk rule allows for that stop distance.

4. Trade management, with a position open::

       fbe calendar --hours 6

   Worth re-running through the session. Events do not move, but the clock does,
   and a stop that sat outside every blackout at 08:00 can sit inside one by
   14:00.

5. Post-market review and the evening journal::

       fbe journal add EURUSD --direction long --entry 1.0850 --stop 1.0812 \
           --exit 1.0902 --followed-plan
       fbe journal review --days 7

   The review is where the engine gets graded: which bias calls were taken,
   which were skipped, and whether the losses came from the bias or from the
   execution. Those are different failures with different fixes.

``fbe doctor`` sits outside the routine. It is the first command to run when
something looks wrong, before assuming the model is at fault: it checks the
config, the API keys, the cache state and whether each source answers.

Exit codes are part of the contract, so the commands can be chained in a shell
script or a cron job without parsing output:

* ``0``: the command did what it was asked.
* ``1``: the command ran but the result is not usable, for example every source
  failed, or ``doctor --strict`` found a warning.
* ``2``: usage error, raised by the argument parser.
* ``3``: the command refused on a guard rule, for example ``size`` inside a
  blackout window without ``--force``.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import math
import os
import time
import webbrowser
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import httpx
import typer

from fbe import config as config_module
from fbe import journal as journal_module
from fbe import report as report_module
from fbe.bias import (
    apply_filters,
    at_least,
    blocking,
    build_pair_biases,
)
from fbe.broker_export import ExportedPosition, ExportFormatError, read_open_positions
from fbe.calendar_guard import (
    CalendarCoverage,
    CoverageGap,
    DailyCalendar,
    blackout_windows,
    coverage_gap,
    global_events,
    is_blacked_out,
    next_clear_time,
)
from fbe.clock import to_sast
from fbe.dashboard.build import DASHBOARD_FORMAT, build_dashboard
from fbe.datasources import ALL_SOURCES, CalendarSource
from fbe.datasources.base import ProbeRequest, SourceError
from fbe.datasources.cache import DiskCache
from fbe.datasources.collect import (
    CollectionResult,
    SourceOutcome,
    SourceStatus,
    collect,
    lookback_start,
)
from fbe.datasources.prices import PricesSource
from fbe.datasources.registry import UNCONSUMED_INDICATORS
from fbe.evaluation import Evaluation, ForwardRow, GroupStats, join_reports
from fbe.evaluation import evaluate as evaluate_record
from fbe.journal import (
    EVIDENCE_THRESHOLD_TRADES,
    BlackoutCheck,
    TradeRecord,
    load,
)
from fbe.pillar_audit import audit_run
from fbe.pillars import default_pillars
from fbe.pipeline import (
    UnusableRunError,
    bias_notes,
    build_run,
    coverage_collapsed,
    daily_calendar,
    filtered_pairs,
    score_notes,
)
from fbe.risk import (
    CONVERSION_PIVOT,
    LIMIT_CONCURRENT,
    LIMIT_CORRELATED,
    LimitReport,
    MissingRateError,
    check_limits,
    pip_size,
    pip_value,
    position_size,
    refusing,
    risk_fraction_for,
)
from fbe.scoring import score_currencies
from fbe.types import (
    BiasReport,
    CalendarEvent,
    Conviction,
    CurrencyScore,
    Direction,
    PairBias,
    PillarName,
    PositionSize,
)
from fbe.universe import G10, MAJORS, split_pair

if TYPE_CHECKING:
    from fbe.config import Config

__all__ = ["app", "journal_app", "GlobalOptions"]

EXIT_OK = 0
"""Everything worked."""

EXIT_UNUSABLE = 1
"""The command ran but its output should not be traded on."""

EXIT_BLOCKED = 3
"""A guard rule refused the request. Not an error, a decision."""


WINDOW_LOOKAROUND = timedelta(days=7)
"""How far either side of the horizon the blackout windows are derived from.

A window is only honest if every release that merges into it was seen. A run
asking for the next four hours, whose window is extended by a speaker twenty
minutes past that horizon, would otherwise print a window ending earlier than
the market reopens, which is a plausible wrong number of exactly the kind
`docs/risk-and-execution.md` is written against.

Seven days because the feed publishes one week at a time, so this reaches
everything the source can hold and costs nothing: the second call is filtered
from the same cached payload rather than fetched again. It is not a threshold
and nothing about the model depends on it; widen it and the answer cannot
change, because there is no eighth day to find.
"""

LABEL_WIDTH = 16
STATUS_WIDTH = 10
"""Column widths for the ``doctor`` verdict lines, matching the layout
published in ``docs/interfaces.md``. A continuation line leaves the label
column blank, so a check that has several things to say still reads as one
check."""

RECORD_WEEKDAYS = frozenset(range(5))
"""``date.weekday()`` values the forward record is expected to cover: Monday
to Friday.

The spot market is shut over the weekend, so a Saturday with no bias is not a
morning anybody missed. Public holidays are a different matter and are counted
as gaps here, because this engine carries no holiday calendar and inventing one
per currency to suppress eight lines a year would be a larger and less reliable
thing than the check itself. A gap that turns out to be Christmas costs the
owner one look; a gap that is never reported costs the month."""


GAP_SAMPLE_LIMIT = 8
"""How many missing mornings the forward-record line names before it stops
listing them and counts the rest.

Eight is enough to show the shape of a gap, a scattered week against a solid
month, and enough to show where the hole starts, which is what the sample is
read for. It does not fit the column layout on one line: a full eight-date
sample runs to about 177 characters and wraps. That is the cost of the
alternative being worse, since a check that answers a three-month hole with
eighty-two lines is one an operator scrolls past, which is the same silence
this check exists to end. The count is always exact; only the listing is
bounded."""


SOURCE_WIDTH = 14
"""Column width for the ``refresh`` per-source lines. Wide enough for
``forexfactory``, which is the longest source key in ``ALL_SOURCES``."""

COUNT_WIDTH = 10
"""Column width for the series and observation counts on a ``refresh`` line, so
the two numbers stay in their columns when one source returns far more than
another."""

RANK_WIDTH = 3
CODE_WIDTH = 5
COMPOSITE_WIDTH = 11
DISPERSION_WIDTH = 6
COVERAGE_WIDTH = 6
PILLAR_WIDTH = 7
"""Column widths for the ``score`` ranking, matching the layout published in
``docs/interfaces.md``. The composite field is wide because it carries an
explicit sign: a bias table where the reader has to work out which way a number
points is the one place a sign must never be implied."""

PILLAR_ABBREVIATIONS: Mapping[PillarName, str] = {
    PillarName.MONETARY: "Mon",
    PillarName.INFLATION: "Inf",
    PillarName.GROWTH: "Gro",
    PillarName.EMPLOYMENT: "Emp",
    PillarName.EXTERNAL: "Ext",
    PillarName.POSITIONING: "Pos",
    PillarName.RISK: "Rsk",
}
"""Three-letter column headings for ``score --pillars``, as published.

Spelled out rather than sliced off the enum because ``risk`` slices to ``Ris``
and the published table says ``Rsk``. A slice would also silently collide the
day two pillars share their first three letters."""

PAIR_WIDTH = 8
DIRECTION_WIDTH = 8
CONVICTION_WIDTH = 8
SPREAD_WIDTH = 8
LEG_WIDTH = 8
AGREEMENT_WIDTH = 7
"""Column widths for the ``bias`` ranked list, matching the layout published in
``docs/interfaces.md``. The spread and both legs are wide because each carries
an explicit sign, and a bias table where the reader has to work out which way a
number points is the one place a sign must never be implied.

``DIRECTION_WIDTH`` is one wider than the longest value it holds. ``neutral``
is seven characters, so a seven-wide field emits no separator at all and the
direction runs into the conviction as ``neutralnone``. `direction_for` returns
`Direction.NEUTRAL` for any spread inside `min_spread_medium`, which
``fbe.bias`` puts at roughly half the 28 pairs on a typical run, so that is the
common row rather than the rare one."""

GRID_LABEL = "base \\ quote"
GRID_LABEL_WIDTH = len(GRID_LABEL)
GRID_CELL_WIDTH = 7
"""Layout of the ``bias --matrix`` grid published in ``docs/interfaces.md``.

The row label is the corner text itself, so the first column is exactly as
wide as the words that name the two axes. A cell is one wider than a signed
two-decimal spread, so ``-2.31`` and ``+0.05`` right-align under a three-letter
code with one space between columns at the widest."""

GRID_DIAGONAL = "."
"""What a currency prints against itself: no bias, not a zero one.

``0.00`` would read as the engine finding two economies level, which is a
finding, and the diagonal is not one. `fbe.report._grid` leaves it ``None``."""

GRID_EMPTY = "-"
"""What a cell prints when the run being shown holds no row for that pair.

Distinct from the diagonal on purpose. The diagonal can never hold a number;
this cell could and does not, either because a filter removed the pair, in
which case the hidden list below names it, or because the run never scored
it. Blank space would say neither and would read as a column the renderer
lost."""

NO_BLOCKERS = "-"
"""What the Notes column prints when a pair carries nothing at all.

Distinct from `ABSENT_CELL` on purpose. ``n/a`` says a number could not be
formed; this says the list of reasons to stand aside is genuinely empty, which
is a finding rather than a gap. An empty cell would say neither and would read
as a column the renderer forgot."""

ABSENT_CELL = "n/a"
"""What a pillar with no data prints, in the table and in the machine formats.

`BasePillar.missing_score` gives an absent pillar a score of ``0.0`` with
``raw`` and ``z`` both ``None``, so the number is there to print and means the
opposite of what it looks like. ``n/a`` is the marker
``src/fbe/templates/report.md.j2`` already uses for the same distinction."""

SHARE_EPSILON = 1e-9
"""Absorbs binary representation when a share is turned into a percentage.

Two columns floor rather than round, and both flatter the run if they do not.
Coverage says part of the pillar weight had no data, so a run at 99.6% must not
print as complete: 100% is the one value a reader treats as needing no further
thought. Agreement says how much of the pillar weight backs the headline, so
69.7% must not print as 70% either, when `ScoringConfig.min_agreement` is the
number standing between that pair and a higher conviction.

Flooring alone would understate instead, because ``0.29 * 100`` is
``28.999999999999996``, so the product is nudged by less than any real
difference in either share before the floor."""

MINUTES_PER_HOUR = 60

KEY_PREFIX_LENGTH = 4
"""Characters of a credential ``--show-keys`` prints. Enough to tell which key
is loaded, not enough to use one."""

CREDENTIAL_FIELDS: tuple[tuple[str, str], ...] = (("FRED_API_KEY", "fred_api_key"),)
"""Credentials ``doctor`` reports on, as the name the vendor documents paired
with the `fbe.config.DataConfig` field holding it. A source that gains a
credential adds a row here, so that an absent key is named rather than showing
up later as an unexplained coverage gap."""


class CheckStatus(StrEnum):
    """One verdict in the ``doctor`` output.

    ``OK`` is nothing to do. ``WARN`` is usable but worth knowing, such as a
    cache past its TTL. ``FAIL`` is a run whose output should not be traded on.
    """

    OK = "ok"
    WARN = "warn"
    FAIL = "fail"


@dataclass(frozen=True, slots=True)
class CheckLine:
    """One printed line of the ``doctor`` report.

    Attributes:
        label: Check name, or the empty string for a continuation line under
            the check above it.
        status: This line's verdict.
        detail: What was found, in plain words.

    """

    label: str
    status: CheckStatus
    detail: str

    def render(self) -> str:
        """Return the line in the published column layout."""
        return (
            f"{self.label:<{LABEL_WIDTH}}"
            f"{self.status.value:<{STATUS_WIDTH}}"
            f"{self.detail}"
        )


@dataclass(frozen=True, slots=True)
class GlobalOptions:
    """The global flags, parked on the Typer context for every command.

    Attributes:
        config_path: Value of ``--config``, or ``None`` for the default lookup.
        offline: Value of ``--offline``.
        verbose: Repeat count of ``-v``.

    """

    config_path: Path | None = None
    offline: bool = False
    verbose: int = 0


class OutputFormat(StrEnum):
    """Machine or human rendering for the tabular commands.

    ``table`` is rich text for a terminal. ``json`` and ``csv`` exist so the
    engine can feed a spreadsheet or another script without screen scraping.
    """

    TABLE = "table"
    JSON = "json"
    CSV = "csv"


class Impact(StrEnum):
    """Minimum calendar impact level to report on."""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


app = typer.Typer(
    name="fbe",
    help=(
        "Relative-value fundamental bias for G10 FX. Supplies the directional "
        "layer only: entries stay with your trendline and channel rules."
    ),
    no_args_is_help=True,
    add_completion=False,
)

journal_app = typer.Typer(
    name="journal",
    help="Trade journal: the evening step of the daily routine.",
    no_args_is_help=True,
)
app.add_typer(journal_app, name="journal")


DATE_FORMATS = ["%Y-%m-%d"]
"""Accepted ``--asof`` input. One format, so dates in reports, filenames and
journal entries never disagree about what 03/04 means."""


@app.callback()
def main(
    ctx: typer.Context,
    config: Annotated[
        Path | None,
        typer.Option(
            "--config",
            "-c",
            help=(
                "Path to a config YAML. Defaults to config.yaml at the repo "
                "root when present, otherwise built-in defaults."
            ),
            exists=False,
            dir_okay=False,
        ),
    ] = None,
    offline: Annotated[
        bool,
        typer.Option(
            "--offline",
            help=(
                "Read the cache only and never touch the network. Makes a run "
                "reproducible and lets you work through a bad connection."
            ),
        ),
    ] = False,
    verbose: Annotated[
        int,
        typer.Option(
            "--verbose",
            "-v",
            count=True,
            help=(
                "Increase log detail. Once shows per-source timings, twice "
                "shows every request and every pillar input."
            ),
        ),
    ] = 0,
) -> None:
    """Capture the global flags onto the Typer context.

    Only capture happens here. Loading the config is deferred to
    `_effective_config` so that ``fbe <command> --help`` stays usable when the
    config file is broken or missing: a tool you cannot ask for help is a poor
    tool to debug with.

    Args:
        ctx: Typer context. The parsed flags are attached to ``ctx.obj``.
        config: Optional path to a config YAML overriding the defaults.
        offline: When true, force `fbe.config.DataConfig.offline`.
        verbose: Repeat count for ``-v``, mapped to a logging level.

    """
    ctx.obj = GlobalOptions(config_path=config, offline=offline, verbose=verbose)


_CONFIG_META_KEY = "fbe.cli.effective_config"
"""Where the resolved config is parked on the context.

``Context.meta`` is shared with every nested context, so the group callback
and each command see the same entry. ``ctx.obj`` would not do: it holds a
frozen `GlobalOptions`, and the point is one config per invocation rather than
one per command.
"""


def _now() -> datetime:
    """Return the current instant in UTC.

    One function rather than a call at each site, so a test can pin the moment
    a horizon is measured from. Every command that needs a wall clock reads it
    through here, and no command reads the local zone: the rendering layer
    converts on the way out, which keeps the arithmetic in UTC where a
    daylight-saving change cannot move it.

    Returns:
        An aware datetime in UTC.

    """
    return datetime.now(UTC)


def _effective_config(ctx: typer.Context) -> Config:
    """Resolve the effective config once per run and cache it on the context.

    Every command reads its config through here rather than loading it again,
    so one invocation of the CLI has exactly one config digest. Commands that
    write a report record that digest, which is what makes an old report
    reproducible.

    ``--offline`` is applied here and is one-way, as `main` documents it:
    passing it forces `fbe.config.DataConfig.offline` true, and omitting it
    leaves whatever the file or the defaults said. There is deliberately no
    way to force online from the command line, because the flag exists to make
    a run reproducible and a flag that can undo that is a flag that will.

    This resolves and does not refuse. A config that `fbe.config.Config.validate`
    would reject still loads, because ``fbe doctor`` reports those problems as
    its first check and a resolver that raised would hide the very thing the
    operator ran ``doctor`` to see.

    Args:
        ctx: Typer context carrying a `GlobalOptions` in ``ctx.obj``.

    Returns:
        The effective `fbe.config.Config`, with ``--offline`` applied. The same
        object on every call within one invocation, not an equal copy.

    Raises:
        RuntimeError: When the context carries no `GlobalOptions`, which means
            the group callback did not run. Falling back to the defaults here
            would silently ignore ``--config`` and ``--offline``.
        fbe.config.ConfigError: When the config file or an ``FBE_`` variable
            cannot be read. Raised from `fbe.config.load_config`, and left to
            reach the operator rather than being turned into a default.

    """
    cached = ctx.meta.get(_CONFIG_META_KEY)
    if isinstance(cached, config_module.Config):
        return cached
    options = ctx.obj
    if not isinstance(options, GlobalOptions):
        raise RuntimeError(
            "the global options are missing from the context, so --config and "
            "--offline would be ignored"
        )
    resolved = config_module.load_config(options.config_path)
    if options.offline:
        resolved = replace(resolved, data=replace(resolved.data, offline=True))
    ctx.meta[_CONFIG_META_KEY] = resolved
    return resolved


def _require_valid_config(config: Config) -> None:
    """Refuse to compute anything on a config `Config.validate` rejects.

    Every command that turns the config into a number calls this first, which
    `docs/interfaces.md` has specified since the command surface was written and
    which nothing implemented. `Config.validate` had one caller in the package,
    inside `_check_config`, reached only from `doctor`: the one command that
    computes no score was the only one that asked.

    The refusal lives here rather than in `_effective_config` because `doctor`
    exists to print these problems, and a resolver that raised would hide the
    thing the operator ran `doctor` to see. It lives in one function rather than
    in each command because the commands still landing should pick it up by
    calling it, not by copying it.

    Args:
        config: The effective config, from `_effective_config`.

    Raises:
        typer.Exit: With `EXIT_UNUSABLE` when `Config.validate` returns anything.
            One is the code `docs/interfaces.md` reserves for "it ran, but the
            result should not be traded on", which is what a config this wrong
            would have produced. Two belongs to the argument parser and the
            arguments are fine.

    Every problem is printed rather than the first, because `Config.validate`
    accumulates them for that reason and an operator fixing them one run at a
    time is an operator running the command five times. They go to stderr, so
    ``fbe score --format csv > monday.csv`` puts the refusal in front of the
    operator instead of into the file where a parser expects rows.

    Nothing is printed and nothing is raised on a valid config. A warning here
    would be read past, which is the failure mode this guard exists to close:
    the run it would have warned about produces a table that looks normal.

    """
    problems = config.validate()
    if not problems:
        return
    typer.echo(
        "This config cannot be used, so nothing was computed. "
        "Fix these and run again, or run fbe doctor for the full check:",
        err=True,
    )
    for problem in problems:
        typer.echo(f"  {problem}", err=True)
    raise typer.Exit(EXIT_UNUSABLE)


def _check_config(config: Config) -> list[CheckLine]:
    """Report every `fbe.config.Config.validate` problem.

    Args:
        config: The effective config.

    Returns:
        One ``ok`` line, or one ``fail`` line per problem. Every problem is
        printed rather than only the first, because they are independent and an
        operator fixing them one run at a time is an operator running this five
        times.

    """
    problems = config.validate()
    if not problems:
        weights = sum(config.scoring.weights.values())
        # risk_per_trade_max is a fraction of account balance, 0.02 for the
        # plan's 2%. The published layout prints a percentage, so it is scaled
        # here and nowhere else.
        cap_pct = config.risk.risk_per_trade_max * 100
        return [
            CheckLine(
                "config",
                CheckStatus.OK,
                f"weights sum to {weights:.3f}, risk cap {cap_pct:.1f}%",
            )
        ]
    return [
        CheckLine("config" if index == 0 else "", CheckStatus.FAIL, problem)
        for index, problem in enumerate(problems)
    ]


def _check_broker(config: Config) -> list[CheckLine]:
    """Report the broker profile's confirmation state and its lot geometry.

    Prints ``min_lot``, ``lot_step`` and ``contract_size`` either way, so a
    reader can compare them against a broker contract specification without
    opening the config. An unconfirmed profile is a ``warn`` rather than a
    ``fail``: the values are usable defaults and the run can proceed, but they
    have not been checked, and under ``--strict`` that warning is what exits 1.
    A profile whose geometry is non-positive is caught earlier by
    `_check_config`, since `Config.validate` refuses it, so this check assumes
    the geometry is at least well formed and speaks only to confirmation.

    Args:
        config: The effective config.

    Returns:
        One line. ``warn`` and unconfirmed, or ``ok`` and confirmed.

    """
    broker = config.broker
    geometry = (
        f"min_lot {broker.min_lot:g}, lot_step {broker.lot_step:g}, "
        f"contract_size {broker.contract_size:g}"
    )
    if broker.confirmed:
        return [
            CheckLine("broker", CheckStatus.OK, f"{broker.name} confirmed: {geometry}")
        ]
    return [
        CheckLine(
            "broker",
            CheckStatus.WARN,
            f"{broker.name} unconfirmed: {geometry}; confirm against the "
            "broker contract and place one minimum-size trade "
            "(docs/risk-and-execution.md section 7)",
        )
    ]


def _check_credentials(config: Config, show_keys: bool) -> list[CheckLine]:
    """Say which credentials are configured, without printing one.

    Args:
        config: The effective config.
        show_keys: Print the first `KEY_PREFIX_LENGTH` characters of each key
            that is present.

    Returns:
        One line per credential in `CREDENTIAL_FIELDS`. An absent key is a
        warning rather than a failure: the source it belongs to becomes a
        recorded coverage gap, and an offline run needs no key at all.

    """
    lines: list[CheckLine] = []
    for index, (name, field_name) in enumerate(CREDENTIAL_FIELDS):
        # Direct access, not getattr with a default: a renamed field must be a
        # loud contract break, not a key reported absent on a machine that has
        # it configured.
        value = getattr(config.data, field_name)
        if value:
            shown = f" ({value[:KEY_PREFIX_LENGTH]}...)" if show_keys else ""
            lines.append(
                CheckLine(
                    "credentials" if index == 0 else "",
                    CheckStatus.OK,
                    f"{name} present{shown}",
                )
            )
        else:
            lines.append(
                CheckLine(
                    "credentials" if index == 0 else "",
                    CheckStatus.WARN,
                    f"{name} absent: that source will report as unavailable",
                )
            )
    return lines


def _check_cache(config: Config) -> list[CheckLine]:
    """Report cache writability, entry count and the age of the oldest entry.

    Args:
        config: The effective config.

    Returns:
        A ``fail`` line when the cache directory cannot be written, since
        nothing can be fetched into it. Testing that writes and removes one
        empty probe file, and creates the directory if it is absent, which is
        the one thing this command does to the disk.

        Otherwise one line reporting the entry count and the oldest age in
        completed hours against ``DataConfig.cache_ttl_hours``, warning when
        the oldest is past it. An
        empty cache is reported as zero entries rather than omitted: a run with
        nothing cached is exactly what an operator is often looking for.

    """
    directory = config.data.cache_dir
    ttl = config.data.cache_ttl_hours
    try:
        directory.mkdir(parents=True, exist_ok=True)
        probe = directory / ".doctor-write-probe"
        probe.write_bytes(b"")
        probe.unlink()
    except OSError as error:
        return [
            CheckLine(
                "cache",
                CheckStatus.FAIL,
                f"{directory} is not writable: {error}",
            )
        ]

    stats = DiskCache(config.data).stats()
    entries = int(sum(source["entries"] for source in stats.values()))
    ages = [
        source["oldest_hours"] for source in stats.values() if "oldest_hours" in source
    ]
    unreadable = int(sum(source.get("unreadable", 0.0) for source in stats.values()))

    if not ages:
        detail = f"{entries} entries (ttl {ttl}h)"
        status = CheckStatus.OK
    else:
        oldest = max(ages)
        # Rounded up, and the verdict below compares the exact figure. Up
        # rather than down because this is a staleness number: a cache printed
        # as younger than it is, is the false comfort that sends an operator
        # looking at the model instead of the data. Rounding to nearest, or
        # down, also prints the same figure either side of the TTL, so two
        # lines showing "12h" would carry opposite verdicts.
        detail = f"{entries} entries, oldest {math.ceil(oldest)}h (ttl {ttl}h)"
        if oldest > ttl:
            detail += ": run fbe refresh"
            status = CheckStatus.WARN
        else:
            status = CheckStatus.OK

    lines = [CheckLine("cache", status, detail)]
    if unreadable:
        lines.append(
            CheckLine(
                "",
                CheckStatus.WARN,
                f"{unreadable} unreadable entries: clear the cache to refetch",
            )
        )
    return lines


def _probe(source: object, timeout: float) -> tuple[CheckStatus, str]:
    """Make one cheap request to a source, to see whether it answers.

    Args:
        source: An instantiated source carrying a ``base_url``.
        timeout: Seconds to wait, applied to the request itself.

    Returns:
        The verdict and the detail to print. A probe that fails is a warning
        rather than a failure: one dead source is a recorded coverage gap, not
        a reason to refuse the whole run.

        A source that describes a `ProbeRequest` is asked that and its 2xx
        body is handed to the request's own check; a body the source does not
        recognise is a warning saying the source answered but did not serve
        its own content, with no latency, because a latency is what made the
        blocked line and the healthy line read the same. A source that
        describes none is judged on the status of a bare GET of ``base_url``,
        which is the verdict it always had: this function cannot tell what a
        source's content looks like, so it does not guess, and guessing with a
        shared decoder would refuse healthy sources whose root serves no data.

    """
    name = getattr(source, "name", "unknown")
    url = getattr(source, "base_url", "")
    if not url:
        return CheckStatus.WARN, f"{name} names no base URL to probe"

    describe = getattr(source, "probe_request", None)
    try:
        request: ProbeRequest | None = describe() if callable(describe) else None
    except Exception as error:  # noqa: BLE001
        # Describing a probe touches no network, so a raise here is a defect
        # in the source, and it is reported as one rather than allowed to
        # take the rest of the report down with it.
        return (
            CheckStatus.WARN,
            f"{name} could not describe a probe: {type(error).__name__}: {error}",
        )
    params: Mapping[str, str] = {}
    if request is not None:
        url = f"{url}{request.path}"
        params = request.params

    # httpx logs the request line at INFO with the full URL, and a source is
    # free to carry a credential in its base URL. `BaseDataSource` pins this
    # when it builds its own client; this call does not go through that client.
    logging.getLogger("httpx").setLevel(logging.WARNING)

    # The probe is the source's own request or it proves nothing. The Bank of
    # England refuses the client default User-Agent with a 403 and answers its
    # database URL with a redirect on every request, so a bare GET reads a
    # healthy provider as refused or as moved. Both settings come off the
    # source, never from here, so the probe and the fetch cannot drift.
    headers: Mapping[str, str] = dict(getattr(source, "default_headers", {}))
    follow_redirects = bool(getattr(source, "follow_redirects", False))

    started = time.monotonic()
    try:
        response = httpx.get(
            url,
            params=params,
            headers=headers,
            follow_redirects=follow_redirects,
            timeout=timeout,
        )
    except httpx.TimeoutException:
        return CheckStatus.WARN, f"{name} unreachable (timeout after {timeout}s)"
    except Exception as error:  # noqa: BLE001
        # Not just httpx.HTTPError: httpx.InvalidURL is not one of those, and a
        # misconfigured base URL must be a reported warning rather than a
        # traceback out of the command that exists to diagnose it.
        return CheckStatus.WARN, f"{name} unreachable ({type(error).__name__})"

    elapsed = (time.monotonic() - started) * 1000
    if response.is_success:
        if request is not None:
            try:
                request.verify(response.content)
            except SourceError as error:
                # The status said success and the body says otherwise. Stooq's
                # anti-bot page arrives exactly like this, and it is the one
                # case an operator running doctor most needs named.
                return (
                    CheckStatus.WARN,
                    f"{name} answered but did not serve its own content: {error}",
                )
        return CheckStatus.OK, f"{name} {elapsed:.0f}ms"
    if response.status_code in (401, 403):
        # The commonest real failure, and it is a credential problem wearing a
        # network problem's clothes. Saying so is the whole point of doctor.
        return (
            CheckStatus.WARN,
            f"{name} refused the request (HTTP {response.status_code}): "
            "check the credential, not the network",
        )
    return CheckStatus.WARN, f"{name} answered HTTP {response.status_code}"


def _check_sources(config: Config, timeout: float) -> list[CheckLine]:
    """Report availability for every source, then probe the usable ones.

    Args:
        config: The effective config.
        timeout: Seconds per probe.

    Returns:
        One comma-joined line naming every source that answered, then one line
        per source that did not, which is the layout the worked example in
        ``docs/interfaces.md`` prints. A source whose ``available`` is still
        scaffolded is reported as unavailable, which is the honest answer and
        is why this command can land before the sources do.

        A ``fail`` line when every source that was actually probed failed,
        since ``docs/interfaces.md`` counts that among the conditions for exit
        1. Every source being scaffolded is not that and stays a warning:
        nothing failed, the phase has not landed yet.

        Nothing here raises. A dead source is what the operator ran this to
        find out about.

    """
    reached: list[str] = []
    problems: list[tuple[CheckStatus, str]] = []
    probed = 0

    for source_class in ALL_SOURCES:
        name = getattr(source_class, "name", source_class.__name__)
        try:
            source = source_class(config.data)
        except Exception as error:  # noqa: BLE001
            # A constructor that raises is a programming error rather than an
            # operational one, so it fails rather than warns, and it says what
            # happened instead of only naming the exception type.
            problems.append(
                (
                    CheckStatus.FAIL,
                    f"{name} could not be constructed: {type(error).__name__}: {error}",
                )
            )
            continue

        try:
            usable = source.available()
        except NotImplementedError:
            problems.append((CheckStatus.WARN, f"{name} scaffolded, not yet built"))
            continue
        except Exception as error:  # noqa: BLE001
            problems.append(
                (
                    CheckStatus.WARN,
                    f"{name} could not report availability: "
                    f"{type(error).__name__}: {error}",
                )
            )
            continue

        if not usable:
            problems.append((CheckStatus.WARN, f"{name} unavailable, not configured"))
            continue
        if config.data.offline:
            reached.append(f"{name} available, offline so no probe")
            continue

        probed += 1
        status, detail = _probe(source, timeout)
        if status is CheckStatus.OK:
            reached.append(detail)
        else:
            problems.append((status, detail))

    lines: list[CheckLine] = []
    if reached:
        lines.append(CheckLine("sources", CheckStatus.OK, ", ".join(reached)))
    if probed and not reached:
        lines.append(
            CheckLine(
                "sources" if not lines else "",
                CheckStatus.FAIL,
                f"all {probed} probed sources failed, so nothing can be fetched",
            )
        )
    for status, detail in problems:
        lines.append(CheckLine("sources" if not lines else "", status, detail))
    if not lines:
        lines.append(
            CheckLine("sources", CheckStatus.WARN, "no sources are registered")
        )
    return lines


def _check_reports(config: Config) -> list[CheckLine]:
    """Report the newest report's digest and name any damaged report on disk.

    The newest report is the one with the latest as-of date in its name, read
    through `fbe.report.asof_in`, as `fbe.report.latest_report` chooses it. Not
    the last name in a sort: ``'0' > '-'``, so ``bias-20260101.json`` sorts
    after every extended-format name, and ``bias-backup.json`` after all of
    them (#293). A name carrying no date is never compared; the record line
    below names it.

    From the newest it decodes the whole file but uses only ``config_digest``
    and ``asof``, rather than reconstructing a report through
    `fbe.report.load_report`, which raises on a sidecar it cannot decode where
    this check exists to report one. Those two keys are the only shape it
    assumes, and Phase 5 should keep both at the top level or update this.

    Every other sidecar is checked from its ends only: the first and last
    non-blank bytes must be ``{`` and ``}``. A report runs to tens of megabytes,
    so decoding every one would make this command slow on a full directory, and
    the damage that happens to these files is a write cut short, which the last
    byte shows. A file corrupted in the middle with both ends intact is not
    caught, and is the cost of reading kilobytes instead of gigabytes.

    Args:
        config: The effective config.

    Returns:
        An ``ok`` line saying there is nothing to diff against when the
        directory is empty, which is the normal state of a fresh checkout. A
        digest that no longer matches is a warning, because the weights have
        moved since and the two runs are not comparable. Then one warning line
        per damaged sidecar other than the newest, each named, because that
        morning will be missing from the Phase 6 evaluation while the record
        line counts it present. Then the record lines.

    """
    directory = config.data.reports_dir
    if directory.exists() and not directory.is_dir():
        return [
            CheckLine(
                "reports",
                CheckStatus.FAIL,
                f"{directory} is not a directory, so no report can be written",
            )
        ]
    sidecars = sorted(directory.glob(report_module.SIDECAR_GLOB))
    if not sidecars:
        return [CheckLine("reports", CheckStatus.OK, "no previous report to diff")]

    # Computed before the digest read and appended to whichever verdict that
    # produces, so a sidecar nobody can decode still gets its record checked.
    # The two findings are independent: one is about the newest file's
    # contents, the other about which days have a file at all.
    record = _check_record(sidecars, _now().date())

    dated: list[tuple[date, Path]] = []
    for sidecar in sidecars:
        try:
            dated.append((report_module.asof_in(sidecar), sidecar))
        except ValueError:
            continue  # named by the record line, never compared
    if not dated:
        return [
            CheckLine("reports", CheckStatus.OK, "no dated report to diff"),
            *record,
        ]
    newest = max(dated, key=lambda item: (item[0], item[1].name))[1]
    damaged = [
        CheckLine(
            "",
            CheckStatus.WARN,
            f"{sidecar.name} is damaged, cut short or empty, so that morning "
            "will be missing from the evaluation",
        )
        for sidecar in sidecars
        if sidecar != newest and not _sidecar_looks_whole(sidecar)
    ]

    try:
        payload = json.loads(newest.read_text(encoding="utf-8"))
        recorded = str(payload["config_digest"])
    except (OSError, ValueError, TypeError, KeyError) as error:
        return [
            CheckLine(
                "reports",
                CheckStatus.WARN,
                f"{newest.name} could not be read ({type(error).__name__})",
            ),
            *damaged,
            *record,
        ]

    asof = str(payload.get("asof", newest.stem))
    if recorded == config.digest():
        return [
            CheckLine(
                "reports", CheckStatus.OK, f"last report {asof}, config digest matches"
            ),
            *damaged,
            *record,
        ]
    return [
        CheckLine(
            "reports",
            CheckStatus.WARN,
            f"last report {asof} used digest {recorded}, not comparable",
        ),
        *damaged,
        *record,
    ]


SIDECAR_END_BYTES = 64
"""How many bytes `_sidecar_looks_whole` reads from each end of a sidecar.
Enough to pass any whitespace a writer leaves around the braces, and a fixed
cost however large the report grows."""


def _sidecar_looks_whole(sidecar: Path) -> bool:
    """Whether a sidecar starts with ``{`` and ends with ``}``.

    Args:
        sidecar: A path matching `fbe.report.SIDECAR_GLOB`.

    Returns:
        False for an empty file, a file cut short mid-write, or one that cannot
        be opened. True does not prove the middle decodes; `_check_reports`
        says why that is the trade it makes.

    """
    try:
        with sidecar.open("rb") as handle:
            head = handle.read(SIDECAR_END_BYTES).lstrip()
            size = handle.seek(0, os.SEEK_END)
            handle.seek(max(0, size - SIDECAR_END_BYTES))
            tail = handle.read().rstrip()
    except OSError:
        return False
    return head.startswith(b"{") and tail.endswith(b"}")


def _weekdays(start: date, end: date) -> list[date]:
    """Return the weekdays from ``start`` up to but not including ``end``.

    Args:
        start: First day considered, included when it is a weekday.
        end: The day the window stops at, excluded.

    Returns:
        Monday-to-Friday dates in order, per `RECORD_WEEKDAYS`. Empty when
        ``end`` is not after ``start``, which is a window holding no days
        rather than an error: a record that begins today has nothing behind it
        to be missing.

    """
    span = (end - start).days
    return [
        day
        for day in (start + timedelta(days=offset) for offset in range(max(span, 0)))
        if day.weekday() in RECORD_WEEKDAYS
    ]


def _check_record(sidecars: Sequence[Path], today: date) -> list[CheckLine]:
    """Report the weekdays between the first report and today that have none.

    Phase 6 rests on an unbroken run of daily biases recorded before the
    outcome was known, and a gap in it cannot be repaired: the macro series
    have been revised since and the cross-sectional scores depended on the rest
    of the universe on the day. So the cost of noticing late is the record
    itself, and this is the only line that makes a missing morning visible
    while the cause can still be fixed.

    Presence is read from the filename and nothing else. Decoding a sidecar to
    establish that it exists would file a damaged report as a morning nobody
    ran, which is a worse answer than either finding on its own: the file is
    there and the day was not missed. The digest line above reports a damaged
    sidecar when it is the newest one, which is the case an operator hits
    first; an older one it does not read is reported by neither line, and that
    gap is `_check_reports`'s rather than this function's.

    Args:
        sidecars: Every path under `fbe.report.SIDECAR_GLOB`, in any order.
        today: The day the window stops before. Excluded, because doctor runs
            before the morning's report at least as often as after it, and a
            check that reports today as missing every morning is one nobody
            reads by Wednesday. For a zone at or ahead of UTC that also
            absorbs the hours-wide difference between the local date a report
            is named with and the UTC date read here.

    Returns:
        One continuation line under the reports check. ``ok`` when every
        expected weekday has a report, naming the span so an unbroken record
        cannot be confused with a check that did not run. ``warn`` naming the
        count and up to `GAP_SAMPLE_LIMIT` of the missing days otherwise: a
        gap is worth acting on and is not a reason to call the install
        unusable, so it becomes an exit 1 only under ``--strict``.

        ``warn`` naming the files, and no gap list at all, when a name the
        glob matched carries no date or carries one after ``today``. An
        undated file could be any morning, so the days around it cannot
        honestly be called missing; a file dated ahead of today sits outside
        the window, and reporting the record around it would assert an
        unbroken span over days nothing examined. Both are reported rather
        than skipped, and the listing is bounded the same way the gap list is.

    """
    dated: list[tuple[date, Path]] = []
    undateable: list[str] = []
    for sidecar in sidecars:
        try:
            dated.append((report_module.asof_in(sidecar), sidecar))
        except ValueError:
            undateable.append(sidecar.name)

    if undateable:
        return [
            CheckLine(
                "",
                CheckStatus.WARN,
                f"{_bounded(undateable)} {_is_are(undateable)} not dated, so "
                f"the forward record cannot be checked",
            )
        ]

    ahead = [path.name for day, path in dated if day > today]
    if ahead:
        # Not a gap and not a missing morning: a file that should not exist
        # yet. Reporting the record around it would mean asserting an
        # unbroken span over days nothing has looked at, which is the one
        # sentence this check exists to make trustworthy.
        return [
            CheckLine(
                "",
                CheckStatus.WARN,
                f"{_bounded(ahead)} {_is_are(ahead)} dated after "
                f"{today.isoformat()}, so the forward record cannot be checked",
            )
        ]

    present = {day for day, _ in dated}
    start = min(present)
    missing = [day for day in _weekdays(start, today) if day not in present]
    if not missing:
        return [
            CheckLine(
                "",
                CheckStatus.OK,
                f"forward record unbroken, {len(present)} "
                f"report{'s' if len(present) != 1 else ''} from "
                f"{start.isoformat()} to {max(present).isoformat()}",
            )
        ]

    return [
        CheckLine(
            "",
            CheckStatus.WARN,
            f"{len(missing)} weekday{'s' if len(missing) != 1 else ''} missing "
            f"from the forward record: "
            f"{_bounded([day.isoformat() for day in missing])}",
        )
    ]


NOT_A_BACKUP_CHECK = "not a backup check"
"""Closes every journal line in ``doctor``, whatever its status. The engine can
see the file and cannot see whether a copy of it exists anywhere else, and a
line reading ``ok`` beside the word journal is otherwise exactly what gets read
as "your record is safe" (#303)."""


def _check_journal(config: Config) -> list[CheckLine]:
    """State what the journal file holds, and nothing about whether it is safe.

    The journal is the one file in the project nothing can recreate, and
    before #328 no command ever mentioned it. This line is facts only: the
    resolved path, so a wrong ``journal_dir`` is visible, the number of
    distinct trades, so a count lower than the owner knows they took can be
    noticed, and the date the newest one opened.

    Args:
        config: The effective config.

    Returns:
        ``ok`` when `fbe.journal.load` reads the file, with the count and the
        newest date. ``warn`` when there is no file: a fresh install has none,
        but after trading starts a missing file is the loss this exists to
        surface, so ``--strict`` exits 1 on it, as it already does for an
        unconfirmed broker. ``fail`` when ``load`` refuses a line, quoting why,
        because a corrupt record is reported rather than counted around.

    """
    path = _journal_path(config)
    if not path.exists():
        return [
            CheckLine(
                "journal",
                CheckStatus.WARN,
                f"no journal at {path}: no trade recorded yet, or it is "
                f"somewhere else; {NOT_A_BACKUP_CHECK}",
            )
        ]
    try:
        records = journal_module.load(path=path)
    except (OSError, ValueError) as error:
        return [
            CheckLine(
                "journal",
                CheckStatus.FAIL,
                f"{path} could not be read: {error}; {NOT_A_BACKUP_CHECK}",
            )
        ]
    # `load` keeps the latest line per trade_id, so a trade journalled at entry
    # and again at exit counts once, and returns them oldest first.
    count = f"{len(records)} trade{'' if len(records) == 1 else 's'}"
    newest = (
        f", newest opened {records[-1].opened_at.date().isoformat()}" if records else ""
    )
    return [
        CheckLine(
            "journal",
            CheckStatus.OK,
            f"{path}: {count}{newest}; {NOT_A_BACKUP_CHECK}",
        )
    ]


def _bounded(items: Sequence[str]) -> str:
    """Join ``items`` for one printed line, listing at most the sample limit.

    Args:
        items: What to list, in the order the reader should see it.

    Returns:
        The first `GAP_SAMPLE_LIMIT` items, comma separated, followed by how
        many were not listed. The count of what is left is exact; only the
        listing is bounded, so nothing is dropped without saying so.

    """
    listed = ", ".join(items[:GAP_SAMPLE_LIMIT])
    if len(items) > GAP_SAMPLE_LIMIT:
        listed += f" and {len(items) - GAP_SAMPLE_LIMIT} more"
    return listed


def _is_are(items: Sequence[str]) -> str:
    """Return the verb agreeing in number with ``items``.

    Args:
        items: What the sentence is about.

    Returns:
        ``is`` or ``are``. A line an operator reads every morning, and one
        that reads as broken is one they stop reading.

    """
    return "is" if len(items) == 1 else "are"


@app.command(
    help=(
        "Check config, credentials, cache and source reachability. Run this "
        "first when the output looks wrong: it answers the four questions "
        "behind almost every bad run, in order, and prints a verdict per "
        "check."
    ),
)
def doctor(
    ctx: typer.Context,
    timeout: Annotated[
        float,
        typer.Option(
            "--timeout",
            help="Seconds to wait for each source reachability probe.",
            min=0.5,
        ),
    ] = 5.0,
    strict: Annotated[
        bool,
        typer.Option(
            "--strict",
            help="Exit non-zero on warnings, not only on hard failures.",
        ),
    ] = False,
    show_keys: Annotated[
        bool,
        typer.Option(
            "--show-keys",
            help=(
                "Print the first four characters of each API key. Off by "
                "default so the output can be pasted anywhere."
            ),
        ),
    ] = False,
) -> None:
    """Check config, credentials, cache and source reachability.

    Run this first whenever the output looks wrong. It answers the four
    questions that explain almost every bad run, in order: is the config valid,
    are the credentials present, is the cache fresh, and are the sources
    answering. Each check prints its own verdict so a single failure does not
    hide the rest.

    Checks performed:
        * `fbe.config.Config.validate` problems, for example pillar weights that
          do not sum to 1.0 or a risk cap above the plan's 2%.
        * The broker profile's confirmation state and its lot geometry. An
          unconfirmed profile warns, so ``--strict`` exits 1 on it, because a
          size built on lot values nobody has checked reads exactly like one
          built on verified values.
        * Presence of ``FRED_API_KEY`` and any other configured credential.
        * Cache directory writability, entry count, and the age of the oldest
          entry against ``cache_ttl_hours``.
        * `fbe.types.DataSource.available` for every registered source, then a
          cheap live probe unless ``--offline`` is set.
        * Whether ``data/reports`` holds a previous report to diff against.

    Args:
        ctx: Typer context carrying the effective config.
        timeout: Per-probe timeout in seconds.
        strict: Treat warnings as failures for the exit code.
        show_keys: Print truncated key prefixes to confirm which key is loaded.

    Raises:
        typer.Exit: With `EXIT_UNUSABLE` when a check fails outright, or when a
            check warns and ``--strict`` is set. A warning on its own exits
            `EXIT_OK`, because a stale cache or an unconfigured source is a run
            worth looking at rather than a run that could not happen.

    """
    failures = 0
    warnings = 0

    def emit(lines: Sequence[CheckLine]) -> None:
        """Print one check's lines now and count their verdicts.

        Printed as each check finishes rather than collected and printed at the
        end, so a check that raises still leaves the verdicts already known on
        the screen. This is the command an operator runs when everything else
        is broken, and it has to be the last thing to withhold what it knows.
        """
        nonlocal failures, warnings
        for line in lines:
            typer.echo(line.render())
            if line.status is CheckStatus.FAIL:
                failures += 1
            elif line.status is CheckStatus.WARN:
                warnings += 1

    try:
        config = _effective_config(ctx)
    except config_module.ConfigError as error:
        # An unknown key or an unreadable file is the commonest config mistake
        # there is, and it is precisely what doctor is run to find. Letting it
        # reach the operator as a traceback, from the one command meant to be
        # usable when nothing else is, would be the worst moment for it.
        #
        # This is the one case where the later checks do not run. They each
        # need a setting the file was supposed to supply, and checking a cache
        # directory the operator did not choose would report on somewhere they
        # are not looking. The `validate` path below is different: that config
        # loaded, so every other check has real settings to work from.
        emit([CheckLine("config", CheckStatus.FAIL, str(error))])
        emit(
            [
                CheckLine(
                    "",
                    CheckStatus.FAIL,
                    "no other check can run until the config file loads",
                )
            ]
        )
        typer.echo(_summarise(failures, warnings))
        raise typer.Exit(EXIT_UNUSABLE) from error

    emit(_check_config(config))
    emit(_check_broker(config))
    emit(_check_credentials(config, show_keys))
    emit(_check_cache(config))
    emit(_check_sources(config, timeout))
    emit(_check_reports(config))
    emit(_check_journal(config))

    typer.echo(_summarise(failures, warnings))

    if failures or (warnings and strict):
        raise typer.Exit(EXIT_UNUSABLE)


def _summarise(failures: int, warnings: int) -> str:
    """Return the closing line counting what was found.

    Args:
        failures: Lines at `CheckStatus.FAIL`.
        warnings: Lines at `CheckStatus.WARN`.

    Returns:
        A count, and nothing about the quality of the engine's results.
        ``doctor`` reports plumbing, and this is the line an operator reads
        first when they already doubt the output.

    """
    if not failures and not warnings:
        return "All checks passed."
    parts = []
    if failures:
        parts.append(f"{failures} failure{'s' if failures != 1 else ''}")
    if warnings:
        parts.append(f"{warnings} warning{'s' if warnings != 1 else ''}")
    return ", ".join(parts) + "."


@app.command(
    help=(
        "Pull fresh data from the sources into the local cache. Kept separate "
        "from scoring, so a failed fetch at 07:00 leaves yesterday's cache "
        "intact and still scoreable."
    ),
)
def refresh(
    ctx: typer.Context,
    source: Annotated[
        list[str] | None,
        typer.Option(
            "--source",
            "-s",
            help=(
                "Refresh only these sources, repeatable, for example "
                "-s fred -s cftc. Default refreshes every available source."
            ),
        ),
    ] = None,
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            "-f",
            help=(
                "Refetch even when the cached copy is inside its TTL. Use "
                "after a data correction or a source outage."
            ),
        ),
    ] = False,
    since: Annotated[
        datetime | None,
        typer.Option(
            "--since",
            formats=DATE_FORMATS,
            help=(
                "Earliest period to fetch, YYYY-MM-DD. Defaults to the "
                "scoring lookback window."
            ),
        ),
    ] = None,
) -> None:
    """Pull fresh data from the sources into the local cache.

    Refresh is deliberately separate from scoring. Scoring runs many times a day
    and must be instant and repeatable; fetching runs once and is the only step
    that can be slow, rate limited or offline. Splitting them also means a
    network failure at 07:00 leaves yesterday's cache intact and scoreable
    rather than leaving the morning with nothing.

    Args:
        ctx: Typer context carrying the effective config.
        source: Restrict the refresh to these source keys.
        force: Ignore cache TTLs and refetch.
        since: Earliest period to request from each source.

    Raises:
        typer.BadParameter: With exit code 2 when ``--source`` names a source
            that does not exist, when ``--since`` is in the future, or when
            ``--force`` is combined with a global ``--offline``. Each would
            otherwise produce an empty run that looked like a successful one.
        typer.Exit: With `EXIT_UNUSABLE` when the run reconciled no
            observations at all, which is every source failing and coverage
            collapsing both, per ``docs/interfaces.md``.

    """
    config = _effective_config(ctx)

    if force and config.data.offline:
        raise typer.BadParameter(
            "--force drops the cached copies so they can be fetched again, and "
            "an offline run cannot fetch them. Together they would empty the "
            "cache and refill none of it. Drop one of the two.",
            param_hint="--force",
        )

    today = date.today()
    try:
        start = (
            since.date()
            if since is not None
            else lookback_start(today, config.scoring.lookback_years)
        )
    except ValueError as error:
        # A negative lookback is a config mistake, and nothing validates it.
        # Reaching the operator as a traceback out of the first command of the
        # morning would be the worst moment for it.
        raise typer.BadParameter(
            f"scoring.lookback_years is unusable: {error}",
            param_hint="--since",
        ) from error
    if start > today:
        raise typer.BadParameter(
            f"--since {start} is in the future, so no source could return "
            "anything for the window",
            param_hint="--since",
        )

    try:
        result = collect(
            config.data,
            start=start,
            end=today,
            sources=ALL_SOURCES,
            selected=source,
            force=force,
        )
    except ValueError as error:
        raise typer.BadParameter(str(error), param_hint="--source") from error

    _render_refresh(result, config, today)
    _refresh_calendar(config)

    if not result.usable:
        raise typer.Exit(EXIT_UNUSABLE)


def _render_refresh(result: CollectionResult, config: Config, asof: date) -> None:
    """Print what a collection did, in the layout ``docs/interfaces.md`` shows.

    Args:
        result: What the collection produced.
        config: The effective config, read for the cache directory only.
        asof: The date the coverage gaps were aged against.

    """
    for outcome in result.outcomes:
        typer.echo(_render_outcome(outcome))
        for line in _render_failures(outcome):
            typer.echo(line)
        for line in _render_unjudged(outcome):
            typer.echo(line)
    for line in _render_gaps(result.gaps, asof):
        typer.echo(line)
    typer.echo(_render_cache(config))


def _render_outcome(outcome: SourceOutcome) -> str:
    """Return one source's line.

    Args:
        outcome: What that source did.

    Returns:
        For a completed source, its series and observation counts and the time
        inside its fetch, followed by how many series the window could not
        judge where there were any: a completed source that served nothing is
        otherwise a clean-looking line with no data behind it. For a partial
        one, the same counts followed by the word partial and how many series
        failed, so the line still reconciles with the cache and still cannot be
        read as a clean fetch. For anything else, the word and the reason,
        because a source that was skipped and a source that returned nothing
        are different facts and an operator chasing a missing currency needs to
        know which one they have.

    """
    label = outcome.source.ljust(SOURCE_WIDTH)
    if outcome.status in (SourceStatus.COMPLETED, SourceStatus.PARTIAL):
        series = f"{outcome.series:,} series".ljust(COUNT_WIDTH + 7)
        observations = f"{outcome.observations:,} observations".ljust(COUNT_WIDTH + 13)
        counts = f"{label}{series}{observations}{outcome.elapsed_seconds:.1f}s"
        if outcome.status is SourceStatus.PARTIAL:
            return f"{counts}  partial ({outcome.detail})"
        if outcome.unjudged:
            # A completed source that judged nothing served nothing, and a bare
            # counts line there reads as a provider with no data rather than a
            # window that asked nothing. See #298.
            return f"{counts}  ({outcome.detail})"
        return counts
    return f"{label}{outcome.status.value} ({outcome.detail})"


def _render_failures(outcome: SourceOutcome) -> list[str]:
    """Return one line per series a series-scoped source could not serve.

    Args:
        outcome: What that source did.

    Returns:
        Empty for a source with no failed series. Otherwise one line each,
        indented under the source's own line and naming the source, the
        currency, the indicator, the word failed and the error, in that order.
        Named rather than counted, because "1 of 39 series failed" tells an
        operator nothing about which currency lost which pillar, and that is
        the only question they have (ADR 0015, rule 2).

    """
    label = f"  {outcome.source}".ljust(SOURCE_WIDTH)
    return [
        f"{label}{failure.currency} {failure.indicator} failed ({failure.error})"
        for failure in outcome.failures
    ]


def _render_unjudged(outcome: SourceOutcome) -> list[str]:
    """Return one line per series whose empty answer proved nothing.

    Args:
        outcome: What that source did.

    Returns:
        Empty for a source that judged every series it asked for. Otherwise one
        line each, indented under the source's own line and naming the source,
        the currency, the indicator and why the window could not answer.

        Named rather than counted, for the reason the failures are: an operator
        reading this is looking for one currency's missing pillar. Worded as
        not judged rather than failed, because the provider answered and the
        request was the thing at fault.

    """
    label = f"  {outcome.source}".ljust(SOURCE_WIDTH)
    return [
        f"{label}{series.currency} {series.indicator} not judged ({series.reason})"
        for series in outcome.unjudged
    ]


def _render_gaps(gaps: Mapping[str, tuple[str, ...]], asof: date) -> list[str]:
    """Return the coverage gap block.

    Args:
        gaps: Indicator key to the currencies with no usable observation in
            this run, exactly as `fbe.datasources.collect.observed_gaps`
            returned it.
        asof: The date the refs were aged against.

    Returns:
        One heading line and one line per indicator, every indicator the
        registry reported and not a sample of them. An empty mapping still
        prints its heading: a silent gap block and a healthy registry would
        otherwise look identical, and that is the difference this command
        exists to show.

    """
    if not gaps:
        return [f"Coverage: no gaps, aged at {asof}."]
    lines = [f"Coverage gaps, aged at {asof}:"]
    for indicator, currencies in sorted(gaps.items()):
        line = f"  {indicator.ljust(SOURCE_WIDTH + 8)}{', '.join(currencies)}"
        if indicator in UNCONSUMED_INDICATORS:
            # Registered so each stays cheap to re-adopt, and read by no
            # pillar, so its gap costs no score. Said on the line because an
            # operator reading eight missing currencies has no other way to
            # tell this gap from one that empties a pillar.
            line += "  (registered, not scored)"
        lines.append(line)
    return lines


def _render_cache(config: Config) -> str:
    """Return the closing cache summary line.

    Args:
        config: The effective config, read for the cache directory.

    Returns:
        The total entry count and the age of the newest entry across every
        source. A cache holding nothing says so rather than reporting zero
        entries newest zero minutes old, which reads as just fetched.

    """
    stats = DiskCache(config.data).stats()
    entries = int(sum(source["entries"] for source in stats.values()))
    ages = [
        source["newest_hours"] for source in stats.values() if "newest_hours" in source
    ]
    if not entries or not ages:
        return "Cache: empty."
    newest = min(ages)
    age = f"{newest * MINUTES_PER_HOUR:.0f}m" if newest < 1.0 else f"{newest:.1f}h"
    return f"Cache: {entries:,} entries, newest {age} old."


@app.command(
    help=(
        "Rank the G10 currencies by composite score, strongest first, with "
        "dispersion across pillars and data coverage. Add --pillars for the "
        "seven scores behind each composite."
    ),
)
def score(
    ctx: typer.Context,
    asof: Annotated[
        datetime | None,
        typer.Option(
            "--asof",
            formats=DATE_FORMATS,
            help=(
                "Score the world as it looked on this date, YYYY-MM-DD. "
                "Observations released later are excluded. Defaults to today."
            ),
        ),
    ] = None,
    output_format: Annotated[
        OutputFormat,
        typer.Option(
            "--format",
            help="Rendering: table for reading, json or csv for piping.",
        ),
    ] = OutputFormat.TABLE,
    pillars: Annotated[
        bool,
        typer.Option(
            "--pillars/--no-pillars",
            help=(
                "Show the seven pillar scores behind each composite. Off gives "
                "the ranking only."
            ),
        ),
    ] = False,
    currency: Annotated[
        list[str] | None,
        typer.Option(
            "--currency",
            "-C",
            help="Limit output to these currencies, repeatable. Ranks still "
            "come from the full universe.",
        ),
    ] = None,
    audit: Annotated[
        bool,
        typer.Option(
            "--audit",
            help="Also print the pillar audit: what each pillar scored, every "
            "absence with its reason, and the pillar cross-correlations.",
        ),
    ] = False,
) -> None:
    """Compute and print the currency ranking with its pillar breakdown.

    Output is one row per G10 currency, ordered strongest to weakest by
    composite score on the -3 to +3 band, with rank, dispersion across pillars
    and data coverage. With ``--pillars`` each pillar score is shown as its own
    column, which is the only way to see whether a composite rests on one
    dominant pillar or on seven that agree.

    Ranks always come from the full universe even when ``--currency`` narrows
    the printed rows, because the scores are cross-sectional: a currency has no
    standing except relative to the others.

    Args:
        ctx: Typer context carrying the effective config.
        asof: Point-in-time cutoff for observations.
        output_format: table, json or csv.
        pillars: Include per-pillar columns.
        currency: Restrict printed rows to these currencies.
        audit: Print `fbe.pillar_audit.PillarAudit.render` after the table. It
            answers what the per-pillar columns cannot: which of three things
            happened to each missing score, and whether two pillars moved
            together across the cross-section closely enough to be one
            measurement carrying two weights. Off by default because it is a
            diagnostic rather than part of the morning read.

    Every printed number is read from a `fbe.types.CurrencyScore` field and
    none is computed here. Composites are on the ``-3`` to ``+3`` band and
    carry an explicit sign, positive meaning fundamentally strong relative to
    the rest of the universe; coverage is a whole percentage, floored. A pillar
    with no usable data prints ``n/a`` rather than its score of ``0.0``, since
    that number means no opinion was formed rather than an opinion of neutral,
    and a currency with no usable data anywhere prints its row with 0% and the
    reasons, then exits `EXIT_UNUSABLE`.

    Raises:
        typer.BadParameter: With exit code 2 when ``--currency`` names a code
            outside `fbe.universe.G10`, when ``--asof`` is in the future, or
            when ``scoring.lookback_years`` cannot produce a window. Each would
            otherwise print a table that looked like a run with no opinions.
        typer.Exit: With `EXIT_UNUSABLE` when `Config.validate` rejects the
            config, before anything is collected or scored; when the cache held
            nothing for the window; and when every currency came back at zero
            coverage, which is the coverage-collapsed case
            ``docs/interfaces.md`` gives for exit 1.

    """
    config = _effective_config(ctx)
    _require_valid_config(config)
    run_date = asof.date() if asof is not None else date.today()
    if run_date > date.today():
        raise typer.BadParameter(
            f"--asof {run_date} is in the future, so every series would be "
            "past its allowance and every currency would score zero on no "
            "data",
            param_hint="--asof",
        )
    wanted = _requested_currencies(currency)

    try:
        start = lookback_start(run_date, config.scoring.lookback_years)
    except ValueError as error:
        # A negative lookback is a config mistake and nothing validates it.
        # `refresh` guards the same call for the same reason; this command is
        # run several times a day, so a traceback here costs more.
        raise typer.BadParameter(
            f"scoring.lookback_years is unusable: {error}",
            param_hint="--asof",
        ) from error

    # Scoring reads the cache and never the network, which is the separation
    # `docs/interfaces.md` opens with: `refresh` is the only command allowed to
    # be slow or to fail on a connection. Passing the config through unchanged
    # would let a rolled-over TTL refetch mid-session, so two runs at the same
    # --asof and the same digest could print different tables with nothing on
    # screen to explain it.
    result = collect(
        replace(config.data, offline=True),
        start=start,
        end=run_date,
        sources=ALL_SOURCES,
    )
    if not result.usable:
        typer.echo(
            "No observations in the cache for this window, so there is nothing "
            "to score. Run fbe refresh to fill it, or fbe doctor to find out "
            "why it is empty."
        )
        raise typer.Exit(EXIT_UNUSABLE)

    scores = score_currencies(
        result.observations,
        default_pillars(config.scoring),
        config.scoring,
        run_date,
    )
    rows = _score_rows(scores, wanted)
    order = _pillar_order(config.scoring) if pillars else None

    if output_format is OutputFormat.JSON:
        typer.echo(_score_json(rows, order, run_date, config.digest()))
    elif output_format is OutputFormat.CSV:
        typer.echo(_score_csv(rows, order, run_date, config.digest()))
        for note in (*score_notes(rows), *_score_working(rows)):
            # CSV has nowhere to put a run-level warning, and dropping it would
            # leave a run on six pillars looking like a run on seven. It goes
            # to stderr so `fbe score --format csv > monday.csv` still writes a
            # file a parser can read.
            typer.echo(note, err=True)
    else:
        _render_score(rows, order, run_date, config.digest())

    if audit:
        # Printed from the full score set rather than from `rows`, which
        # --currency may have narrowed: every figure in the audit is
        # cross-sectional, and auditing a subset would quietly change what the
        # correlations are computed over.
        typer.echo(
            audit_run(scores, config_digest=config.digest(), asof=run_date).render(),
            nl=False,
        )

    if coverage_collapsed(scores):
        # Every currency scored on nothing. The rows still print, with 0% and
        # the reasons, because the issue asks for the absence to be visible
        # rather than hidden. The exit code is what a script reads, and
        # `docs/interfaces.md` reserves 1 for coverage collapsing.
        raise typer.Exit(EXIT_UNUSABLE)


def _requested_currencies(currency: Sequence[str] | None) -> tuple[str, ...] | None:
    """Normalise ``--currency`` and refuse a code outside the universe.

    Args:
        currency: The repeated option, or ``None`` for every currency.

    Returns:
        Upper-cased codes in the order given, or ``None`` when no filter was
        asked for.

    Raises:
        typer.BadParameter: When a code is not in `fbe.universe.G10`. A filter
            that matches nothing would print an empty table and exit zero,
            which is indistinguishable from a run that scored the universe and
            found no opinions worth printing.

    """
    if not currency:
        return None
    wanted = tuple(code.strip().upper() for code in currency)
    unknown = [code for code in wanted if code not in G10]
    if unknown:
        raise typer.BadParameter(
            f"{', '.join(unknown)} is not in the scored universe. "
            f"This engine scores {', '.join(G10)}.",
            param_hint="--currency",
        )
    return wanted


def _score_rows(
    scores: Sequence[CurrencyScore], wanted: Sequence[str] | None
) -> tuple[CurrencyScore, ...]:
    """Order the rows strongest first and apply the row filter.

    Args:
        scores: What the scorer returned.
        wanted: Codes to keep, or ``None`` for all of them.

    Returns:
        The rows to print, ordered by `CurrencyScore.rank`, which is strongest
        first because that is how the scorer assigns it.

        Ordered on the rank rather than by re-deriving "composite descending,
        ISO code breaking a tie". That rule already lives in
        `fbe.scoring.score_currencies`, and a second copy of it here can
        disagree with the first: change the tie-break upstream and this table
        would print rank 3 above rank 2, with the rank column contradicting the
        row order and nothing saying which is right. A row with no rank sorts
        last, since there is nothing to place it by.

    """
    kept = [row for row in scores if wanted is None or row.currency in wanted]
    kept.sort(key=lambda row: (row.rank is None, row.rank or 0, row.currency))
    return tuple(kept)


def _pillar_order(config: config_module.ScoringConfig) -> tuple[PillarName, ...]:
    """Return the pillars in configured-weight order, heaviest first.

    Args:
        config: The run's scoring configuration.

    Returns:
        Every pillar, sorted by weight descending. Ties keep `PillarName`'s own
        declaration order, which runs from the fastest and heaviest driver to
        the slowest, so the four pillars sharing 0.10 stay in the order the
        published example prints them. That comes from `sorted` being stable
        over a list already in declaration order, not from a second sort key: a
        tiebreak on the index was written here first and could not change the
        result for any weight map, which is a line that reads as load-bearing
        and is not.

        A weight missing from the map raises rather than parking that pillar
        last. `fbe.scoring.score_currencies` would raise on the same lookup, so
        a quiet default here would only move where the operator meets it.

    """
    return tuple(sorted(PillarName, key=lambda name: -config.weights[name]))


def _pillar_cell(score: CurrencyScore, name: PillarName) -> float | None:
    """Return one pillar's score for one currency, or ``None`` if it has none.

    Args:
        score: The currency's row.
        name: Which pillar's column.

    Returns:
        `PillarScore.score` when the pillar scored this currency, and ``None``
        when it did not. Absence is read from ``z``, not from the score: an
        unscored pillar carries ``0.0`` and that number means no opinion was
        formed rather than an opinion of neutral. A pillar missing from the
        mapping entirely, which is how a pillar switched off for the run
        arrives, is the same answer.

    """
    found = score.pillars.get(name)
    if found is None or found.z is None:
        return None
    return found.score


def _share_percent(share: float) -> int:
    """Return a ``0.0`` to ``1.0`` share as a whole percentage, never rounded up.

    Args:
        share: The fraction to print. Coverage, the share of pillar weight
            that had usable data, and agreement, the share of pillar weight
            pointing the way the headline does. Both run ``0.0`` to ``1.0``
            and both flatter the run when rounded up, so both floor.

    Returns:
        The percentage, floored. See `SHARE_EPSILON` for why the floor is
        nudged and why it is a floor at all.

    One function for both columns rather than the same expression twice. The
    knowledge here is the flooring rule and the epsilon, and two copies of a
    rounding rule disagree eventually with nothing on screen to say which
    table is which.

    """
    return math.floor(share * 100.0 + SHARE_EPSILON)


def _score_working(rows: Sequence[CurrencyScore]) -> tuple[str, ...]:
    """Collect the working behind the pillars that did score, row by row.

    Args:
        rows: The rows being printed.

    Returns:
        Each distinct non-empty note from a scored pillar, in first-seen order.

        Separate from `fbe.pipeline.score_notes` because the two answer different
        questions. A note from an unscored pillar says something went wrong
        with the run and repeats identically across the universe. A note from a
        scored pillar is `BasePillar._notes`, the working behind that one
        currency's headline number, which is per currency by nature and never
        repeats. Publishing the second as a warning tells a reader that eight
        things went wrong on a run where nothing did.

        Still deduplicated, because a pillar is free to write the same sentence
        for two currencies and printing it twice helps nobody.

    """
    seen: list[str] = []
    for row in rows:
        for score in row.pillars.values():
            if score.z is not None and score.notes and score.notes not in seen:
                seen.append(score.notes)
    return tuple(seen)


def _run_header(asof: date, digest: str) -> str:
    """Return the line that ties a printed table to the run that made it.

    Shared by ``score`` and ``bias``, which publish the same line in
    ``docs/interfaces.md``. Two copies of it could drift into two different
    ideas of which run a table came from, which is the one question the line
    exists to answer.
    """
    return f"asof {asof.isoformat()}   config {digest}"


def _score_columns(order: Sequence[PillarName] | None) -> str:
    """Return the column headings, with the pillar columns when asked for."""
    line = (
        f"{'#':>{RANK_WIDTH}}"
        f"{'CCY':>{CODE_WIDTH}}"
        f"{'Composite':>{COMPOSITE_WIDTH}}"
        f"{'Disp':>{DISPERSION_WIDTH}}"
        f"{'Cov':>{COVERAGE_WIDTH}}"
    )
    if order is None:
        return line
    return line + "".join(
        f"{PILLAR_ABBREVIATIONS[name]:>{PILLAR_WIDTH}}" for name in order
    )


def _score_line(score: CurrencyScore, order: Sequence[PillarName] | None) -> str:
    """Return one currency's row in the published layout.

    Args:
        score: The currency's row.
        order: Pillar columns to append, or ``None`` for the ranking only.

    Returns:
        The rank, code, composite, dispersion and coverage, every one of them
        read off the dataclass. The rank is `CurrencyScore.rank` and not the
        row's position, because the scores are cross-sectional and a narrowed
        list still ranks against the whole universe. A row carrying no rank
        prints `ABSENT_CELL`: ``0`` would be a plausible rank and would sort
        above first place, which is the quiet default this repository refuses
        everywhere else.

    """
    rank = ABSENT_CELL if score.rank is None else str(score.rank)
    line = (
        f"{rank:>{RANK_WIDTH}}"
        f"{score.currency:>{CODE_WIDTH}}"
        f"{score.composite:>+{COMPOSITE_WIDTH}.2f}"
        f"{score.dispersion:>{DISPERSION_WIDTH}.2f}"
        f"{str(_share_percent(score.coverage)) + '%':>{COVERAGE_WIDTH}}"
    )
    if order is None:
        return line
    for name in order:
        value = _pillar_cell(score, name)
        cell = ABSENT_CELL if value is None else f"{value:+.2f}"
        line += f"{cell:>{PILLAR_WIDTH}}"
    return line


def _render_score(
    rows: Sequence[CurrencyScore],
    order: Sequence[PillarName] | None,
    asof: date,
    digest: str,
) -> None:
    """Print the ranking in the layout ``docs/interfaces.md`` publishes."""
    typer.echo(_run_header(asof, digest))
    typer.echo("")
    typer.echo(_score_columns(order))
    for score in rows:
        typer.echo(_score_line(score, order))
    notes = score_notes(rows)
    working = _score_working(rows)
    if notes or working:
        typer.echo("")
        for note in (*notes, *working):
            typer.echo(note)


def _score_payload(
    rows: Sequence[CurrencyScore], order: Sequence[PillarName] | None
) -> list[dict[str, object]]:
    """Return the rows as plain data, shared by both machine formats.

    One builder for both, so a formatter cannot round the table and not the
    JSON, or carry a field in one and drop it in the other.
    """
    payload: list[dict[str, object]] = []
    for score in rows:
        row: dict[str, object] = {
            "rank": score.rank,
            "currency": score.currency,
            "composite": score.composite,
            "dispersion": score.dispersion,
            "coverage": score.coverage,
        }
        if order is not None:
            row["pillars"] = {name.value: _pillar_cell(score, name) for name in order}
        payload.append(row)
    return payload


def _score_json(
    rows: Sequence[CurrencyScore],
    order: Sequence[PillarName] | None,
    asof: date,
    digest: str,
) -> str:
    """Return the ranking as JSON, carrying the run's own identifiers."""
    return json.dumps(
        {
            "asof": asof.isoformat(),
            "config_digest": digest,
            "currencies": _score_payload(rows, order),
            "warnings": list(score_notes(rows)),
            "working": list(_score_working(rows)),
        },
        indent=2,
    )


def _score_csv(
    rows: Sequence[CurrencyScore],
    order: Sequence[PillarName] | None,
    asof: date,
    digest: str,
) -> str:
    """Return the ranking as CSV, with one column per pillar when asked for.

    Args:
        rows: The rows to write.
        order: Pillar columns to append, or ``None`` for the ranking only.
        asof: The run's date.
        digest: The run's config digest.

    Returns:
        The rows, each carrying ``asof`` and ``config_digest`` as columns.
        Those two are run-level facts and repeat on every line, which is how a
        flat format states one. They are carried because a saved CSV is the one
        rendering that outlives the terminal it was printed in, and a file of
        composites that cannot be tied to the weights that produced it is a
        file nobody can check later.

        An absent pillar is an empty field rather than a zero, the same
        distinction the table draws with ``n/a``. A spreadsheet reading ``0``
        for a pillar that never ran would average it in.

    Warnings are not here. CSV has no row-level place for a run-level sentence,
    so the caller sends them to stderr, which keeps a redirected file parseable
    while still putting the reason in front of the person who ran it.

    """
    columns = ["rank", "currency", "composite", "dispersion", "coverage"]
    if order is not None:
        columns += [name.value for name in order]
    columns += ["asof", "config_digest"]
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=columns, lineterminator="\n")
    writer.writeheader()
    for row in _score_payload(rows, order):
        flat: dict[str, object] = {key: row[key] for key in columns if key in row}
        for name in order or ():
            value = row["pillars"][name.value]  # type: ignore[index]
            flat[name.value] = "" if value is None else value
        flat["asof"] = asof.isoformat()
        flat["config_digest"] = digest
        writer.writerow(flat)
    return buffer.getvalue().rstrip("\n")


@app.command(
    help=(
        "Rank the directional calls by the width of the fundamental gap. A "
        "pair bias is the difference between two currency scores. --ranked is "
        "the list; --matrix is the same pairs as a base against quote grid."
    ),
)
def bias(
    ctx: typer.Context,
    asof: Annotated[
        datetime | None,
        typer.Option(
            "--asof",
            formats=DATE_FORMATS,
            help="Point-in-time cutoff, YYYY-MM-DD. Defaults to today.",
        ),
    ] = None,
    majors: Annotated[
        bool,
        typer.Option(
            "--majors/--all-pairs",
            help=(
                "Restrict to the seven dollar majors. The plan's low-spread "
                "rule points here first on a small account."
            ),
        ),
    ] = False,
    min_conviction: Annotated[
        Conviction,
        typer.Option(
            "--min-conviction",
            help="Drop pairs below this conviction level.",
        ),
    ] = Conviction.NONE,
    tradeable_only: Annotated[
        bool,
        typer.Option(
            "--tradeable-only",
            help=(
                "Hide pairs the filters refused. Most often no_edge, meaning "
                "the model has no view, rather than an execution problem."
            ),
        ),
    ] = False,
    matrix: Annotated[
        bool,
        typer.Option(
            "--matrix/--ranked",
            help=(
                "Lay the pairs out base down the rows and quote across, every "
                "cell read along its own row. Table or json; --top and csv "
                "are list options and are refused with it."
            ),
        ),
    ] = False,
    top: Annotated[
        int | None,
        typer.Option(
            "--top",
            "-n",
            help="Show only the strongest N pairs of the ranked list.",
            min=1,
        ),
    ] = None,
    output_format: Annotated[
        OutputFormat,
        typer.Option("--format", help="Rendering: table, json or csv."),
    ] = OutputFormat.TABLE,
) -> None:
    """Print the pair matrix and the ranked directional calls.

    A pair bias is the difference between two currency scores, never a score of
    its own. The ranked view sorts by the size of that spread, so the top of the
    list is where the fundamental disagreement between two economies is widest.
    The matrix view lays the same pairs out base against quote, and reading
    down one column shows every other currency against that one, which is
    the moment to notice the trade is the currency and not the pair.

    The grid is `fbe.report._grid`'s and is printed as handed. Half its cells
    are mirrors of the run's rows, and the negation, the swap of the legs and
    the inversion of the direction happen there and nowhere here: a second
    copy of that arithmetic is a second place for the lower triangle to point
    the wrong way. The grid is built from the rows the filters kept, so a
    hidden pair is an empty cell and is named below the grid as it is below
    the list.

    Filters compose: ``--majors --min-conviction medium --tradeable-only`` is
    the pre-market narrowing. It is not `fbe.bias.shortlist`, which the report
    uses and which orders by conviction before width and drops any pair sharing
    a leg with one already taken. The two lists differ in order and in
    membership, and this command applies no leg-exclusion rule.

    Args:
        ctx: Typer context carrying the effective config.
        asof: Point-in-time cutoff for observations.
        majors: Restrict to `fbe.universe.MAJORS`.
        min_conviction: Minimum `fbe.types.Conviction` to include.
        tradeable_only: Drop pairs with blockers set.
        matrix: Render the grid instead of the ranked list.
        top: Truncate the ranked list. Refused with ``matrix``: a grid has no
            top, and ignoring the option would print 56 cells under a flag
            that asked for fewer.
        output_format: table, json or csv.

    Every printed number and every printed marker is read from a
    `fbe.types.PairBias` field. Nothing here differences two scores, decides a
    direction, grades a conviction or judges a blocker: `fbe.bias` does all
    four and this command renders what it is handed. A spread carries an
    explicit sign, positive meaning the base currency's fundamentals sit above
    the quote's; agreement is a whole percentage of pillar weight, floored,
    and not a count of pillars.

    A pair a filter removed is listed under the table with the reason rather
    than dropped. A pair missing from the list is indistinguishable from a
    pair the engine never scored, and the second is the one worth knowing
    about.

    Raises:
        typer.BadParameter: With exit code 2 when ``--asof`` is in the future,
            when ``scoring.lookback_years`` cannot produce a window, or when
            ``--matrix`` is combined with ``--top`` or ``--format csv``. The
            first two would otherwise print a table that looked like a run
            rather than a refusal. A CSV of the grid is a flat list of 56
            cells, 28 of them pairs written backwards, and a pair list is the
            one thing a mirrored cell must never reach.
        typer.Exit: With `EXIT_UNUSABLE` when `Config.validate` rejects the
            config, before anything is collected or scored, and when the cache
            held nothing for the window, so an empty table cannot read as a
            working engine with no opinions.

    """
    config = _effective_config(ctx)
    _require_valid_config(config)
    run_date = asof.date() if asof is not None else date.today()
    if run_date > date.today():
        raise typer.BadParameter(
            f"--asof {run_date} is in the future, so every series would be "
            "past its allowance and every pair would come back flat",
            param_hint="--asof",
        )
    if matrix and top is not None:
        raise typer.BadParameter(
            "--top shortens the ranked list and the grid has no top. Drop "
            "--top, or use --ranked.",
            param_hint="--top",
        )
    if matrix and output_format is OutputFormat.CSV:
        raise typer.BadParameter(
            "--format csv is the ranked list as a file. The grid has no flat "
            "form that keeps its mirrored cells out of a pair list; use "
            "--format json for the grid, or --ranked for the csv.",
            param_hint="--format",
        )

    try:
        start = lookback_start(run_date, config.scoring.lookback_years)
    except ValueError as error:
        raise typer.BadParameter(
            f"scoring.lookback_years is unusable: {error}",
            param_hint="--asof",
        ) from error

    # Reads the cache and never the network, for the reason `score` gives at
    # the same call: a rolled-over TTL refetching mid-session would let two
    # runs at the same --asof and the same digest print different tables with
    # nothing on screen to explain it.
    result = collect(
        replace(config.data, offline=True),
        start=start,
        end=run_date,
        sources=ALL_SOURCES,
    )
    if not result.usable:
        typer.echo(
            "No observations in the cache for this window, so there is nothing "
            "to difference. Run fbe refresh to fill it, or fbe doctor to find "
            "out why it is empty."
        )
        raise typer.Exit(EXIT_UNUSABLE)

    scores = score_currencies(
        result.observations,
        default_pillars(config.scoring),
        config.scoring,
        run_date,
    )
    by_currency = {score.currency: score for score in scores}
    # Filtered before the view filters run, and over every pair rather than
    # the printed ones. A pair hidden by --majors still has to carry its real
    # blockers, because --majors is a change of view and the hidden list below
    # states why each pair went.
    daily = _daily_calendar(config, run_date)
    filtered = filtered_pairs(
        build_pair_biases(scores, config, run_date),
        by_currency,
        config,
        run_date,
        daily,
    )
    shown, hidden = _bias_rows(filtered, majors, min_conviction, tradeable_only)
    notes = bias_notes(consulted=daily is not None)

    if matrix:
        grid = report_module._grid(shown)
        if output_format is OutputFormat.JSON:
            typer.echo(
                _matrix_json(grid, hidden, majors, run_date, config.digest(), notes)
            )
        else:
            _render_matrix(grid, hidden, majors, run_date, config.digest(), notes)
    elif output_format is OutputFormat.JSON:
        typer.echo(
            _bias_json(shown, hidden, top, majors, run_date, config.digest(), notes)
        )
    elif output_format is OutputFormat.CSV:
        typer.echo(_bias_csv(shown, top, run_date, config.digest()))
        for line in (*_hidden_lines(hidden, majors), *notes):
            # CSV has no row-level place for a run-level statement, and both
            # the hidden pairs and the notes are exactly that. They go to
            # stderr so `fbe bias --format csv > monday.csv` still writes a
            # file a parser can read, with the reasons still in front of
            # whoever ran it. The same split `score` makes with its warnings.
            typer.echo(line, err=True)
    else:
        _render_bias(shown, hidden, top, majors, run_date, config.digest(), notes)

    if coverage_collapsed(scores):
        # Every currency scored on nothing, so every spread is a difference
        # between two zeros and every pair prints +0.00 with a direction of
        # neutral. The rows still print, because the absence is what there is
        # to see, but `docs/interfaces.md` reserves exit 1 for coverage
        # collapsing and a script chaining this command reads a zero as a
        # working engine with no opinions. `score` refuses the same run for
        # the same reason.
        raise typer.Exit(EXIT_UNUSABLE)


def _daily_calendar(config: Config, run_date: date) -> DailyCalendar | None:
    """Read the day's calendar with the CLI's clock, `_now`.

    The reader every morning command hands to `fbe.pipeline`. It stays here,
    rather than each command binding the clock itself, so a test can switch the
    network fetch off for every command at once by replacing this one name.

    Args:
        config: The effective config.
        run_date: The run's date.

    Returns:
        What `fbe.pipeline.daily_calendar` returns for ``run_date`` at `_now`.

    """
    return daily_calendar(config, run_date, _now())


def _refresh_calendar(config: Config) -> None:
    """Fetch this week's calendar into the cache and say what it holds.

    So a report run ``--offline`` after the morning refresh reads the same
    week. A failure is printed, not raised: the series refresh has already
    succeeded or failed on its own terms, and the report marks every pair
    ``event:unknown`` when it cannot read the week.

    Args:
        config: The effective config. Nothing is fetched offline.

    """
    if config.data.offline:
        return
    source = CalendarSource(config.data)
    now = _now()
    try:
        events = source.events(
            list(G10),
            now - timedelta(days=1),
            now + timedelta(days=7),
            min_impact=Impact.LOW.value,
        )
    except SourceError as error:
        typer.echo(
            f"Calendar: not cached ({error}). A report today marks every pair "
            "event:unknown until it can be read."
        )
        return
    horizon = source.horizon()
    through = f", through {to_sast(horizon):%Y-%m-%d %H:%M %Z}" if horizon else ""
    typer.echo(f"Calendar: {len(events)} events cached{through}.")


def _bias_rows(
    biases: Sequence[PairBias],
    majors: bool,
    min_conviction: Conviction,
    tradeable_only: bool,
) -> tuple[tuple[PairBias, ...], tuple[tuple[PairBias, str], ...]]:
    """Split the run into the rows to print and the rows a filter removed.

    Args:
        biases: Every pair the bias layer produced, already filtered by
            `fbe.bias.apply_filters`.
        majors: Restrict the pool to `fbe.universe.MAJORS`.
        min_conviction: The floor a pair must reach to be printed.
        tradeable_only: Drop pairs whose ``tradeable`` is ``False``.

    Returns:
        The kept rows, and the removed rows each paired with the reason it
        went. Both ordered widest spread first.

        The reason is built here, from the same comparison that removed the
        row, rather than by a renderer asking the question again. Two
        evaluations of one decision can disagree, and the disagreement shows up
        as a pair listed as hidden with an empty reason, or with a clause
        naming a filter that did not remove it.

        ``--majors`` narrows the pool and does not populate the removed list.
        It is a choice of which market to look at rather than a judgement about
        a pair, and the published example counts three majors hidden out of
        seven rather than twenty-four pairs hidden out of twenty-eight.

        ``tradeable`` is read from the field rather than from whether
        ``blockers`` is empty. Three of the eight strings `fbe.bias.BLOCKERS`
        declares do not block, and an offline run carries two of them on every
        pair, so a filter keying on the presence of a marker would hide the
        entire run.

    """
    pool = [row for row in biases if not majors or row.pair in MAJORS]
    pool.sort(key=_bias_order)
    kept: list[PairBias] = []
    removed: list[tuple[PairBias, str]] = []
    for row in pool:
        reasons: list[str] = []
        if not at_least(row.conviction, min_conviction):
            reasons.append(
                f"conviction {row.conviction.value}, below {min_conviction.value}"
            )
        if tradeable_only and not row.tradeable:
            # Only the kinds that block. The whole tuple would name
            # `cost:unchecked` and `event:unchecked`, two checks that never
            # ran, as reasons this pair was dropped. `fbe.bias.blocking` holds
            # the longest-prefix rule that tells them apart, which is bias
            # layer knowledge and not a renderer's to reimplement.
            stoppers = blocking(row.blockers)
            reasons.append(
                "blocked: " + ", ".join(stoppers)
                if stoppers
                else "not tradeable, with no blocker recorded"
            )
        if reasons:
            removed.append((row, "; ".join(reasons)))
        else:
            kept.append(row)
    return tuple(kept), tuple(removed)


def _bias_order(bias_row: PairBias) -> tuple[float, str]:
    """Sort key placing the widest disagreement first.

    Args:
        bias_row: The row being placed.

    Returns:
        The negated absolute spread, then the pair code.

        On the width and not the signed value. The spread is
        ``composite(base) - composite(quote)``, so its sign says which leg is
        stronger and carries no information about how much the two economies
        disagree. Sorting on it descending would put every short pair below
        every long one and bury the widest disagreement in the run in the
        middle of the table.

        The pair code breaks a tie so two pairs at the same width print in the
        same order on every run. Without it the order falls out of whatever
        `fbe.universe.ALL_PAIRS` happened to hand over, and a table that
        reorders itself between two runs at the same ``--asof`` cannot be
        diffed.

    """
    return (-abs(bias_row.spread), bias_row.pair)


def _hidden_lines(
    hidden: Sequence[tuple[PairBias, str]], majors: bool
) -> tuple[str, ...]:
    """Return the hidden-pairs block, heading included, or nothing at all.

    Args:
        hidden: The removed rows with their reasons, already ordered.
        majors: Whether the pool was narrowed, which names it in the heading.

    Returns:
        The heading and one indented line per removed pair, or an empty tuple
        when nothing was removed. Nothing rather than a heading reading zero: a
        run where every pair survived should not have to be read past.

        The reason arrives with the row rather than being worked out here, so
        this function states a decision it did not make and cannot contradict.

    """
    if not hidden:
        return ()
    pool = "majors" if majors else "pairs"
    lines = [f"{len(hidden)} {pool} hidden by the filters:"]
    for row, reason in hidden:
        lines.append(f"  {row.pair}  spread {row.spread:+.2f}, {reason}")
    return tuple(lines)


def _bias_columns() -> str:
    """Return the column headings in the published layout."""
    return (
        f"{'Pair':<{PAIR_WIDTH}}"
        f"{'Dir':<{DIRECTION_WIDTH}}"
        f"{'Conv':<{CONVICTION_WIDTH}}"
        f"{'Spread':>{SPREAD_WIDTH}}"
        f"{'Base':>{LEG_WIDTH}}"
        f"{'Quote':>{LEG_WIDTH}}"
        f"{'Agree':>{AGREEMENT_WIDTH}}"
        "  Notes"
    )


def _bias_line(bias_row: PairBias) -> str:
    """Return one pair's row in the published layout.

    Args:
        bias_row: The row to print.

    Returns:
        The pair, direction, conviction, spread, both legs' composites,
        agreement and the blockers, every one of them read off the dataclass.

        The direction is `PairBias.direction` and not the sign of the spread.
        `fbe.bias.build_pair_biases` forces `Direction.NEUTRAL` whenever
        conviction is `Conviction.NONE`, however wide the spread, so a wide
        spread with no direction is a state the engine really produces and a
        renderer reading the sign would print a call over the engine's own
        refusal to make one.

        The blockers print verbatim, including the ones that do not block. An
        offline run carries ``cost:unchecked`` and ``event:unchecked`` on
        every pair, and those two say the checks never ran rather than that
        they passed. A marker that is not rendered does not exist.

    """
    notes = ", ".join(bias_row.blockers) if bias_row.blockers else NO_BLOCKERS
    return (
        f"{bias_row.pair:<{PAIR_WIDTH}}"
        f"{bias_row.direction.value:<{DIRECTION_WIDTH}}"
        f"{bias_row.conviction.value:<{CONVICTION_WIDTH}}"
        f"{bias_row.spread:>+{SPREAD_WIDTH}.2f}"
        f"{bias_row.base_score:>+{LEG_WIDTH}.2f}"
        f"{bias_row.quote_score:>+{LEG_WIDTH}.2f}"
        f"{str(_share_percent(bias_row.agreement)) + '%':>{AGREEMENT_WIDTH}}"
        f"  {notes}"
    )


def _render_bias(
    shown: Sequence[PairBias],
    hidden: Sequence[tuple[PairBias, str]],
    top: int | None,
    majors: bool,
    asof: date,
    digest: str,
    notes: Sequence[str],
) -> None:
    """Print the ranked list in the layout ``docs/interfaces.md`` publishes."""
    typer.echo(_run_header(asof, digest))
    typer.echo("")
    typer.echo(_bias_columns())
    for row in _truncate(shown, top):
        typer.echo(_bias_line(row))
    lines = _hidden_lines(hidden, majors)
    if lines:
        typer.echo("")
        for line in lines:
            typer.echo(line)
    if notes:
        typer.echo("")
        for note in notes:
            typer.echo(note)


def _render_matrix(
    grid: Mapping[str, Mapping[str, PairBias | None]],
    hidden: Sequence[tuple[PairBias, str]],
    majors: bool,
    asof: date,
    digest: str,
    notes: Sequence[str],
) -> None:
    """Print the grid in the layout ``docs/interfaces.md`` publishes.

    Every number is ``cell.spread`` as found. The grid arrives already
    oriented, so a cell on USD's row under EUR is USD against EUR and its sign
    is printed, never flipped, here.
    """
    typer.echo(_run_header(asof, digest))
    typer.echo("")
    typer.echo(_matrix_columns(tuple(grid)))
    for base, row in grid.items():
        typer.echo(_matrix_line(base, row))
    lines = _hidden_lines(hidden, majors)
    if lines:
        typer.echo("")
        for line in lines:
            typer.echo(line)
    if notes:
        typer.echo("")
        for note in notes:
            typer.echo(note)


def _matrix_columns(quotes: Sequence[str]) -> str:
    """Return the header row: the corner label, then the quotes across."""
    return f"{GRID_LABEL:<{GRID_LABEL_WIDTH}}" + "".join(
        f"{quote:>{GRID_CELL_WIDTH}}" for quote in quotes
    )


def _matrix_line(base: str, row: Mapping[str, PairBias | None]) -> str:
    """Return one base currency's row of the grid.

    A ``None`` cell is the diagonal when the quote is the base, and an empty
    cell otherwise. The two print differently because they mean different
    things: one can never hold a number and the other could have.
    """
    cells = []
    for quote, cell in row.items():
        if cell is not None:
            cells.append(f"{cell.spread:>+{GRID_CELL_WIDTH}.2f}")
        elif quote == base:
            cells.append(f"{GRID_DIAGONAL:>{GRID_CELL_WIDTH}}")
        else:
            cells.append(f"{GRID_EMPTY:>{GRID_CELL_WIDTH}}")
    return f"{base:<{GRID_LABEL_WIDTH}}" + "".join(cells)


def _matrix_json(
    grid: Mapping[str, Mapping[str, PairBias | None]],
    hidden: Sequence[tuple[PairBias, str]],
    majors: bool,
    asof: date,
    digest: str,
    notes: Sequence[str],
) -> str:
    """Return the grid as JSON, nested base then quote.

    A cell carries the same fields as a ranked row, through the same builder,
    so the two renderings cannot disagree about what a pair is. The nesting
    is the point: ``grid[base][quote]`` cannot be read as a list of pairs, and
    a mirrored cell's ``pair`` is the cell's own name rather than market
    convention, which the ``view`` key says up front. Empty cells and the
    diagonal are both ``null``; the diagonal is the one where base and quote
    are equal.
    """
    payload = {
        base: {
            quote: None if cell is None else _bias_payload([cell])[0]
            for quote, cell in row.items()
        }
        for base, row in grid.items()
    }
    return json.dumps(
        {
            "asof": asof.isoformat(),
            "config_digest": digest,
            "view": "matrix",
            "grid": payload,
            "hidden": _hidden_payload(hidden),
            "pool": "majors" if majors else "all",
            "warnings": list(notes),
        },
        indent=2,
    )


def _truncate(rows: Sequence[PairBias], top: int | None) -> Sequence[PairBias]:
    """Return at most ``top`` rows, keeping the order.

    ``--top`` is a change of view and not a filter. It shortens what is
    printed and does not move a pair into the hidden list, which is why it is
    applied here rather than in `_bias_rows`: a pair below the cut was not
    rejected by anything and has no reason to give.
    """
    return rows if top is None else rows[:top]


def _bias_payload(rows: Sequence[PairBias]) -> list[dict[str, object]]:
    """Return the rows as plain data, shared by both machine formats.

    One builder for both, so a formatter cannot carry a field in one and drop
    it in the other, or round the table and not the JSON.
    """
    return [
        {
            "pair": row.pair,
            "base": row.base,
            "quote": row.quote,
            "direction": row.direction.value,
            "conviction": row.conviction.value,
            "spread": row.spread,
            "base_score": row.base_score,
            "quote_score": row.quote_score,
            "agreement": row.agreement,
            "tradeable": row.tradeable,
            "blockers": list(row.blockers),
        }
        for row in rows
    ]


def _hidden_payload(hidden: Sequence[tuple[PairBias, str]]) -> list[dict[str, object]]:
    """Return the hidden rows as plain data, each carrying the reason it went.

    Shared by both JSON views, so the list and the grid cannot disagree about
    what a hidden pair looks like or lose the reason in one of them.
    """
    rows = _bias_payload([row for row, _ in hidden])
    for payload_row, (_, reason) in zip(rows, hidden, strict=True):
        payload_row["reason"] = reason
    return rows


def _bias_json(
    shown: Sequence[PairBias],
    hidden: Sequence[tuple[PairBias, str]],
    top: int | None,
    majors: bool,
    asof: date,
    digest: str,
    notes: Sequence[str],
) -> str:
    """Return the ranked list as JSON, carrying the run's own identifiers.

    The hidden pairs are a key of their own rather than being omitted. A
    consumer that only reads ``pairs`` sees the same list the table prints,
    and one that wants to know what went can find out without rerunning the
    command without its filters.
    """
    return json.dumps(
        {
            "asof": asof.isoformat(),
            "config_digest": digest,
            "pairs": _bias_payload(_truncate(shown, top)),
            "hidden": _hidden_payload(hidden),
            "pool": "majors" if majors else "all",
            "warnings": list(notes),
        },
        indent=2,
    )


def _bias_csv(
    shown: Sequence[PairBias],
    top: int | None,
    asof: date,
    digest: str,
) -> str:
    """Return the ranked list as CSV, with the run's identifiers on every line.

    ``asof`` and ``config_digest`` are run-level facts and repeat on every
    row, which is how a flat format states one. They are carried because a
    saved CSV is the one rendering that outlives the terminal it was printed
    in, and a file of directional calls that cannot be tied to the weights
    that produced them is a file nobody can check later.

    ``blockers`` is a JSON array in one field. Two of the eight kinds carry a
    payload, ``"event: <reason>"`` and ``"event:unknown: <reason>"``, and the
    reason names the release and its scheduled time, so it holds spaces and
    can hold a comma. Any single-character delimiter therefore tears the one
    blocker a reader most needs intact: a space join turns
    ``event: FOMC at 18:00 UTC`` into five further entries, four of which are
    ``FOMC``, ``at``, ``18:00`` and ``UTC``. JSON is the only encoding here
    that a consumer can reverse without knowing which kinds carry a payload.
    """
    columns = [
        "pair",
        "base",
        "quote",
        "direction",
        "conviction",
        "spread",
        "base_score",
        "quote_score",
        "agreement",
        "tradeable",
        "blockers",
        "asof",
        "config_digest",
    ]
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=columns, lineterminator="\n")
    writer.writeheader()
    for row in _bias_payload(_truncate(shown, top)):
        flat = dict(row)
        blockers = flat["blockers"]
        assert isinstance(blockers, list)
        flat["blockers"] = json.dumps([str(entry) for entry in blockers])
        flat["asof"] = asof.isoformat()
        flat["config_digest"] = digest
        writer.writerow(flat)
    return buffer.getvalue().rstrip("\n")


@app.command(
    help=(
        "List upcoming releases and the blackout windows they create, so "
        "'avoid high-impact news' has clock times and affected pairs "
        "attached. The morning routine step."
    ),
)
def calendar(
    ctx: typer.Context,
    hours: Annotated[
        int,
        typer.Option(
            "--hours",
            "-H",
            help="Horizon in hours from now. 24 covers the morning review.",
            min=1,
        ),
    ] = 24,
    currency: Annotated[
        list[str] | None,
        typer.Option(
            "--currency",
            "-C",
            help="Only events for these currencies, repeatable.",
        ),
    ] = None,
    pair: Annotated[
        list[str] | None,
        typer.Option(
            "--pair",
            "-p",
            help=(
                "Only events touching either leg of these pairs, repeatable. "
                "The check to run before pressing the button."
            ),
        ),
    ] = None,
    impact: Annotated[
        Impact,
        typer.Option(
            "--impact",
            help="Minimum published impact level to show.",
        ),
    ] = Impact.HIGH,
    blackouts: Annotated[
        bool,
        typer.Option(
            "--blackouts/--events",
            help=(
                "Show the merged blackout windows per pair rather than the "
                "underlying event list."
            ),
        ),
    ] = False,
    output_format: Annotated[
        OutputFormat,
        typer.Option("--format", help="Rendering: table, json or csv."),
    ] = OutputFormat.TABLE,
) -> None:
    """List upcoming releases and the blackout windows they create.

    This is the morning routine step. The plan says to avoid trading during
    high-impact news, which is only actionable once "high impact" has a clock
    time attached to it and a list of which pairs it touches. Each event is
    expanded into a window using the configured minutes before and after, then
    overlapping and touching windows are merged so the output is a short list
    of times to stand aside rather than a wall of releases.

    Merged across the selection rather than per pair, which is what this
    docstring used to say. `fbe.calendar_guard.blackout_windows` states the
    rule it implements, "windows are not per-currency here", and leaves
    filtering to the pair being traded to `fbe.calendar_guard.is_blacked_out`.
    So ``--currency`` and ``--pair`` decide which releases are in the
    selection, and the windows are that selection's shape. Asking for one pair
    gives that pair's windows by construction; asking for none gives the
    calendar's.

    Times print in the local timezone with the UTC offset shown, because a
    calendar that is ambiguous about the hour is worse than no calendar. The
    offset is on every stamp rather than stated once in a header: a reader
    scanning one row acts on that row. The arithmetic stays in UTC and the
    conversion happens on the way out, so a daylight-saving change cannot move
    a window.

    **Which releases are listed and which close the market are two questions.**
    ``--impact`` answers the first: it is the floor
    `fbe.datasources.calendar.CalendarSource.events` filters on, and this
    command never re-applies it. `fbe.calendar_guard.is_high_impact` answers
    the second, inside `fbe.calendar_guard.blackout_windows`, and it reads the
    trading plan's own keyword list as well as the feed's rating. So a
    Medium-rated release with no keyword is listed at ``--impact medium`` and
    closes nothing, and a Medium-rated CPI print closes the market at any
    floor, including one that leaves it off the page.

    That second fact is why the windows are derived from a **wider** fetch than
    the list. Two calls go to the source: the horizon at the requested floor,
    which is what a person reads, and `WINDOW_LOOKAROUND` either side of it at
    the lowest floor, which is what the windows are built from. Deriving them
    from the listed slice would lose two things, both quietly: a window held
    open by a release just past the horizon, printed as reopening before it
    does, and a window from a release the floor excluded. The second call is
    filtered from the same cached payload, so it is not a second fetch.

    A window is reported whole if any part of it touches the horizon, and it is
    never trimmed to fit. What a trader needs from a window is when it ends.

    **A failed fetch and a quiet week are different facts.** An empty calendar
    clears every blackout at once, and this is the command a person reads
    before deciding the morning is quiet, so a failure names its category from
    `fbe.calendar_guard.CoverageGap`, says what the publisher said, and exits
    `EXIT_UNUSABLE` rather than printing a page with no rows on it. Coverage
    that succeeds but does not reach the end of the horizon is a third answer
    again: it prints how far the data does reach and exits `EXIT_OK`, because
    the feed publishes one week at a time, so every Friday run is short of the
    following Monday and refusing on it would refuse every Friday.

    Args:
        ctx: Typer context carrying the effective config.
        hours: Horizon in hours from now.
        currency: Restrict to these currencies. Case-insensitive, and a code
            outside `G10` is a usage error rather than a filter matching
            nothing, which would render as a quiet morning.
        pair: Restrict to events touching either leg of these pairs. Both legs,
            because a filter matching only the quote currency would hide every
            EUR, GBP, AUD and NZD release on the dollar pairs the plan trades.
            ``GLOBAL`` events arrive whatever the filter, which is the source's
            own rule: an event with no single currency can move any of them,
            and a reader who cannot see the row cannot judge it either.
        impact: Minimum published impact level to show. ``Holiday`` is not a
            level and no floor admits it, per
            `fbe.datasources.calendar.IMPACT_SEVERITY`.
        blackouts: Show merged windows instead of raw events. A table choice
            only: both views carry both lists in ``json`` and ``csv``, so a
            consumer never has to run the command twice and compare two
            fetches.
        output_format: table, json or csv. The machine formats carry UTC ISO
            times, which keep their ``+00:00``, because a spreadsheet given a
            local time with no offset reads it as its own. ``csv`` cannot nest,
            so events and windows share one shape and a ``kind`` column says
            which a row is.

    Raises:
        typer.BadParameter: With exit code 2 on a currency outside `G10`, a
            pair that is not six characters, or a pair with a leg outside
            `G10`.
        typer.Exit: With `EXIT_UNUSABLE` when the calendar fetch fails, which
            is the one case where printing nothing would read as good news.

    """
    config = _effective_config(ctx)
    now = _now()
    end = now + timedelta(hours=hours)
    wanted = _calendar_currencies(currency, pair)

    source = CalendarSource(config.data)
    try:
        events = tuple(source.events(wanted, now, end, min_impact=impact.value))
        surrounding = tuple(
            source.events(
                wanted,
                now - WINDOW_LOOKAROUND,
                end + WINDOW_LOOKAROUND,
                min_impact=Impact.LOW.value,
            )
        )
    except SourceError as error:
        # Reported through `coverage_gap` rather than as a bare error string, so
        # the three categories are named by the guard that defines them. A
        # failed fetch with a cached week underneath it is a different morning
        # from one with nothing at all, and the operator's next step differs.
        failed = CalendarCoverage(
            events=(),
            covers_through=source.horizon(),
            fetch_ok=False,
            fetch_error=str(error),
        )
        gap = coverage_gap(failed, end)
        detail = f"{gap[0].value}: {gap[1]}" if gap is not None else str(error)
        typer.echo(f"Calendar fetch failed. {detail}")
        typer.echo(
            "No window is reported, because an empty calendar and a failed "
            "fetch are different facts and only one of them is quiet. Check "
            "both legs by hand before trading."
        )
        raise typer.Exit(EXIT_UNUSABLE) from error

    coverage = CalendarCoverage(events=events, covers_through=source.horizon())
    gap = coverage_gap(coverage, end)
    windows = _windows_touching(blackout_windows(surrounding, config.data), now, end)

    if output_format is OutputFormat.JSON:
        typer.echo(
            _calendar_json(
                now, end, hours, wanted, impact, events, surrounding, windows, gap
            )
        )
        return
    if output_format is OutputFormat.CSV:
        typer.echo(_calendar_csv(events, surrounding, windows, gap))
        return

    for line in _calendar_table(
        now, end, hours, events, surrounding, windows, gap, blackouts
    ):
        typer.echo(line)


def _calendar_currencies(
    currency: Sequence[str] | None,
    pair: Sequence[str] | None,
) -> tuple[str, ...]:
    """Resolve the currency filters into the set to ask the source for.

    Both filters narrow the same axis, so they are resolved together into one
    set rather than applied in sequence. ``--pair EURUSD --currency JPY`` means
    all three currencies, which is what a trader watching a cross and a yen
    release wants, and it is also the only reading that does not depend on the
    order the options were written in.

    Args:
        currency: ISO 4217 codes from ``--currency``, case-insensitive.
        pair: Six-character pairs from ``--pair``, either leg matching.

    Returns:
        The currencies to request, sorted so the request is reproducible. Every
        G10 currency when neither filter was given, which is the source's own
        idea of no filter rather than a special value it has to interpret.

        `fbe.datasources.calendar.CalendarSource.events` adds its ``GLOBAL``
        events to every request whatever this returns, because an event with no
        single currency can move any of them. So a pair filter narrows the
        named currencies and does not suppress those, which is deliberate on a
        listing: `fbe.calendar_guard.is_blacked_out` matches a ``GLOBAL`` event
        against neither leg, and a reader who cannot see the row cannot make up
        their own mind about it either.

    Raises:
        typer.BadParameter: With exit code 2 when a currency is not in `G10`,
            when a pair is not six characters, or when either of its legs is
            not in `G10`. A filter that matched nothing would render as a quiet
            morning, which is the one output this command must never invent.

    """
    wanted: set[str] = set()
    for code in currency or ():
        folded = code.strip().upper()
        if folded not in G10:
            raise typer.BadParameter(
                f"{code!r} is not one of the G10 currencies {sorted(G10)}. A "
                f"filter matching no currency prints an empty calendar, which "
                f"reads as a quiet morning.",
                param_hint="--currency",
            )
        wanted.add(folded)
    for entry in pair or ():
        wanted.update(_calendar_pair_legs(entry))
    return tuple(sorted(wanted)) if wanted else tuple(sorted(G10))


def _calendar_pair_legs(entry: str) -> tuple[str, str]:
    """Split one ``--pair`` value into its two legs, or refuse it.

    Args:
        entry: A six-character pair in market convention, any case.

    Returns:
        ``(base, quote)`` upper-cased.

    Raises:
        typer.BadParameter: With exit code 2 when the value is not six
            characters or a leg is not in `G10`. `fbe.universe.split_pair`
            checks length and nothing else, so ``EURXAU`` splits as cleanly as
            ``EURUSD`` and would filter the calendar down to one real leg
            while looking like it had matched both.

    """
    normalised = entry.strip().upper()
    try:
        base, quote = split_pair(normalised)
    except ValueError as error:
        raise typer.BadParameter(
            f"{entry!r} is not a six-character pair: {error}",
            param_hint="--pair",
        ) from error
    for leg in (base, quote):
        if leg not in G10:
            raise typer.BadParameter(
                f"{entry!r} has a leg {leg!r} that is not a G10 currency, so "
                f"this filter would hide every release on the leg that is.",
                param_hint="--pair",
            )
    return base, quote


def _offset(moment: datetime) -> str:
    """Render an aware datetime's UTC offset as ``+HH:MM``.

    Args:
        moment: An aware datetime, already converted to the zone to show.

    Returns:
        The offset with a colon, which is what ISO 8601 and every reader
        expect. ``%z`` alone gives ``+0200``, and the two spellings on one page
        invite the question of whether they mean the same thing.

    """
    raw = moment.strftime("%z")
    return f"{raw[:3]}:{raw[3:]}"


def _local_stamp(moment: datetime) -> str:
    """Render a moment in the local zone, with the day and the offset.

    Args:
        moment: An aware datetime in any zone.

    Returns:
        ``Wed 16 Sep 15:30 +02:00``. The offset is on every stamp rather than
        stated once in a header, because a reader scanning one row acts on that
        row: ``docs/interfaces.md`` puts it plainly, a calendar that is
        ambiguous about the hour is worse than no calendar.

    """
    local = moment.astimezone()
    return f"{local.strftime('%a %d %b %H:%M')} {_offset(local)}"


def _local_clock(moment: datetime) -> str:
    """Render just the local clock time, for the second end of a window.

    Args:
        moment: An aware datetime in any zone.

    Returns:
        ``17:00``, with no offset and no date. Used only where the same row
        already carries both, so the offset is never the thing left out.

    """
    return moment.astimezone().strftime("%H:%M")


def _windows_touching(
    windows: Sequence[tuple[datetime, datetime]],
    start: datetime,
    end: datetime,
) -> tuple[tuple[datetime, datetime], ...]:
    """Keep the windows that overlap the horizon, whole.

    Selection rather than arithmetic: no window is trimmed to the horizon and
    none is merged here. A window that opens before the run and closes inside
    it is kept at its real length, because a trader reading one needs to know
    when it ends and not when the page stops looking.

    Args:
        windows: Merged windows from `fbe.calendar_guard.blackout_windows`,
            derived over `WINDOW_LOOKAROUND` either side of the horizon.
        start: The start of the horizon, in UTC.
        end: The end of the horizon, in UTC.

    Returns:
        Those windows intersecting ``[start, end]``, inclusive at both ends so
        one touching the horizon's edge is reported rather than dropped.

    """
    return tuple(
        (opens, closes) for opens, closes in windows if closes >= start and opens <= end
    )


def _window_for(
    event: CalendarEvent,
    windows: Sequence[tuple[datetime, datetime]],
) -> tuple[datetime, datetime] | None:
    """Find the window a listed event sits in, for the row it prints on.

    Attribution for display, not a guard decision. Which events close the
    market is `fbe.calendar_guard.is_high_impact`'s call and the windows are
    `fbe.calendar_guard.blackout_windows`'s; this only asks which of those
    windows, if any, contains this event's scheduled time.

    Args:
        event: One listed event.
        windows: The merged windows for this run, in UTC.

    Returns:
        The containing window, or ``None`` when the event produced none, which
        is every event the impact floor admitted and the guard did not treat as
        high impact. Containment is inclusive at both ends, matching
        `fbe.calendar_guard.is_blacked_out`, so an event on a boundary is
        reported inside rather than falling between two rows.

    """
    scheduled = event.scheduled_for.astimezone(UTC)
    for opens, closes in windows:
        if opens <= scheduled <= closes:
            return (opens, closes)
    return None


def _window_events(
    window: tuple[datetime, datetime],
    events: Sequence[CalendarEvent],
) -> tuple[str, ...]:
    """Name the listed events inside one window, for its row.

    Args:
        window: One merged window, in UTC.
        events: The listed events for this run.

    Returns:
        ``CCY Title`` for each event inside, in time order. Empty when the
        window came from an event the filters excluded from the listing, which
        a caller renders as such rather than as a window nobody asked for.

    """
    opens, closes = window
    return tuple(
        f"{event.currency} {event.title}"
        for event in sorted(events, key=lambda item: item.scheduled_for)
        if opens <= event.scheduled_for.astimezone(UTC) <= closes
    )


def _coverage_line(
    gap: tuple[CoverageGap, str] | None,
    end: datetime,
) -> str | None:
    """Say how far the calendar reaches when it does not reach the horizon.

    Args:
        gap: What `fbe.calendar_guard.coverage_gap` returned for ``end``.
        end: The end of the requested horizon, in UTC.

    Returns:
        One line naming the category and the moment coverage ends, or ``None``
        when the data covers the whole horizon. Nothing is printed in that
        case: a caveat on every run is a caveat nobody reads, and the feed
        publishes a week at a time so most mornings genuinely are covered.

    """
    if gap is None:
        return None
    kind, reason = gap
    return (
        f"Coverage does not reach the end of the horizon "
        f"{_local_stamp(end)} ({kind.value}): {reason}."
    )


def _calendar_table(
    now: datetime,
    end: datetime,
    hours: int,
    events: Sequence[CalendarEvent],
    surrounding: Sequence[CalendarEvent],
    windows: Sequence[tuple[datetime, datetime]],
    gap: tuple[CoverageGap, str] | None,
    blackouts: bool,
) -> list[str]:
    """Render the calendar for a terminal, in the layout ``docs/interfaces.md`` shows.

    Args:
        now: The instant the horizon is measured from, in UTC.
        end: The end of the horizon, in UTC.
        hours: The horizon in hours, as asked for.
        events: The listed events, in time order.
        surrounding: Every release either side of the horizon, which is what
            the windows were derived from and what names them. A window can be
            held open by a release outside the horizon, and a row naming only
            the ones inside it would read as a window with no cause.
        windows: The merged blackout windows, already narrowed to the horizon.
        gap: What `fbe.calendar_guard.coverage_gap` said about ``end``.
        blackouts: True for the merged windows, false for the event list.

    Returns:
        The lines to print, header first. Times are local with the offset on
        every stamp; the arithmetic behind them stayed in UTC.

    """
    lines = [
        f"Local time {_local_stamp(now)}, horizon {hours}h to {_local_stamp(end)}",
        "",
    ]
    if blackouts:
        lines.append(f"{'From':<24} {'To':<8} Releases")
        for window in windows:
            opens, closes = window
            named = _window_events(window, surrounding) or ("none listed",)
            lines.append(
                f"{_local_stamp(opens):<24} {_local_clock(closes):<8} "
                f"{'; '.join(named)}"
            )
        if not windows:
            lines.append(
                f"No blackout window in the next {hours}h from the releases "
                f"this run can see."
            )
    else:
        lines.append(f"{'When':<24} {'CCY':<4} {'Impact':<8} {'Release':<34} Blackout")
        for event in events:
            covering = _window_for(event, windows)
            blackout = (
                f"{_local_clock(covering[0])} - {_local_clock(covering[1])}"
                if covering is not None
                else "-"
            )
            lines.append(
                f"{_local_stamp(event.scheduled_for):<24} {event.currency:<4} "
                f"{event.impact:<8} {event.title:<34} {blackout}"
            )
        if not events:
            lines.append(f"No release at this impact in the next {hours}h.")
    line = _coverage_line(gap, end)
    if line is not None:
        lines.extend(("", line))
    return lines


def _calendar_payload(
    now: datetime,
    end: datetime,
    hours: int,
    wanted: Sequence[str],
    impact: Impact,
    events: Sequence[CalendarEvent],
    surrounding: Sequence[CalendarEvent],
    windows: Sequence[tuple[datetime, datetime]],
    gap: tuple[CoverageGap, str] | None,
) -> dict[str, object]:
    """Build the machine view of one run, shared by the JSON rendering.

    Both the events and the windows are always present, whichever table
    ``--blackouts`` chose. That flag decides what a person reads, not what the
    run knew, and a consumer that had to run the command twice to get both
    would be comparing two fetches.

    Args:
        now: The instant the horizon is measured from, in UTC.
        end: The end of the horizon, in UTC.
        hours: The horizon in hours.
        wanted: The currencies requested.
        impact: The impact floor applied.
        events: The listed events.
        surrounding: Every release the windows were derived from.
        windows: The merged windows, narrowed to the horizon.
        gap: What `fbe.calendar_guard.coverage_gap` said about ``end``.

    Returns:
        Plain data. Every moment is a UTC ISO string, which carries ``+00:00``
        rather than dropping the offset, so a consumer in another zone cannot
        read a naive time as local.

    """
    return {
        "now": now.isoformat(),
        "horizon_hours": hours,
        "horizon_end": end.isoformat(),
        "currencies": list(wanted),
        "impact_floor": impact.value,
        "coverage": {
            "gap": None if gap is None else gap[0].value,
            "reason": None if gap is None else gap[1],
        },
        "events": [
            {
                "scheduled_for": event.scheduled_for.astimezone(UTC).isoformat(),
                "currency": event.currency,
                "impact": event.impact,
                "title": event.title,
                "blackout": _blackout_payload(event, windows),
            }
            for event in events
        ],
        "windows": [
            {
                "opens": opens.isoformat(),
                "closes": closes.isoformat(),
                "releases": list(_window_events((opens, closes), surrounding)),
            }
            for opens, closes in windows
        ],
    }


def _blackout_payload(
    event: CalendarEvent,
    windows: Sequence[tuple[datetime, datetime]],
) -> dict[str, str] | None:
    """Render one event's containing window for the machine view.

    Args:
        event: One listed event.
        windows: The merged windows for this run.

    Returns:
        The window's two ends as UTC ISO strings, or ``None`` where the guard
        gave this event no window. ``None`` rather than an empty mapping,
        because a consumer testing the key would read ``{}`` as a window with
        no times in it.

    """
    covering = _window_for(event, windows)
    if covering is None:
        return None
    return {"opens": covering[0].isoformat(), "closes": covering[1].isoformat()}


def _calendar_json(
    now: datetime,
    end: datetime,
    hours: int,
    wanted: Sequence[str],
    impact: Impact,
    events: Sequence[CalendarEvent],
    surrounding: Sequence[CalendarEvent],
    windows: Sequence[tuple[datetime, datetime]],
    gap: tuple[CoverageGap, str] | None,
) -> str:
    """Return the run as JSON, events and windows together."""
    return json.dumps(
        _calendar_payload(
            now, end, hours, wanted, impact, events, surrounding, windows, gap
        ),
        indent=2,
    )


def _calendar_csv(
    events: Sequence[CalendarEvent],
    surrounding: Sequence[CalendarEvent],
    windows: Sequence[tuple[datetime, datetime]],
    gap: tuple[CoverageGap, str] | None,
) -> str:
    """Return the run as CSV, one row per event and one per window.

    A flat format cannot nest, so the two kinds share a shape and a ``kind``
    column says which a row is. The alternative, two tables separated by a
    blank line, is not CSV and no parser would read it.

    Args:
        events: The listed events.
        surrounding: Every release the windows were derived from, which names
            them on the window rows.
        windows: The merged windows, narrowed to the horizon.
        gap: What `fbe.calendar_guard.coverage_gap` said about the horizon,
            carried as its own row when there is one. The table prints that
            caveat and the JSON carries it, so leaving it out of this format
            would be the unrendered marker ADR 0002 rule 3 forbids: a consumer
            reading three window rows would have no way to learn that the data
            stops before the horizon does.

    Returns:
        CSV text with a header row. Times are UTC ISO strings, as in the JSON,
        because a spreadsheet given local times with no offset silently treats
        them as its own.

    """
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(("kind", "starts", "ends", "currency", "impact", "title"))
    for event in events:
        writer.writerow(
            (
                "event",
                event.scheduled_for.astimezone(UTC).isoformat(),
                "",
                event.currency,
                event.impact,
                event.title,
            )
        )
    for opens, closes in windows:
        writer.writerow(
            (
                "window",
                opens.isoformat(),
                closes.isoformat(),
                "",
                "",
                "; ".join(_window_events((opens, closes), surrounding)),
            )
        )
    if gap is not None:
        writer.writerow(("coverage", "", "", "", gap[0].value, gap[1]))
    return buffer.getvalue().rstrip("\r\n")


@app.command(
    help=(
        "Size a proposed trade from its stop distance, inside the risk band "
        "RiskConfig holds. Entry and stop are named options because two bare "
        "numbers on a command line are easy to transpose."
    ),
)
def size(
    ctx: typer.Context,
    pair: Annotated[
        str,
        typer.Argument(help="Pair in market convention, for example EURUSD."),
    ],
    entry: Annotated[
        float,
        typer.Option("--entry", "-e", help="Planned entry price."),
    ],
    stop: Annotated[
        float,
        typer.Option(
            "--stop",
            "-s",
            help=(
                "Stop price, placed beyond the trendline or channel as the "
                "plan requires. Distance from entry sets the size."
            ),
        ),
    ],
    conviction: Annotated[
        Conviction | None,
        typer.Option(
            "--conviction",
            help=(
                "Override the engine's conviction for this pair. Use when the "
                "technical setup is better or worse than the bias alone."
            ),
        ),
    ] = None,
    direction: Annotated[
        Direction | None,
        typer.Option(
            "--direction",
            help=(
                "Override the engine's direction. Sizing a trade against the "
                "engine's bias is allowed, but it is printed as a warning."
            ),
        ),
    ] = None,
    balance: Annotated[
        float | None,
        typer.Option(
            "--balance",
            "-b",
            help="Account balance. Defaults to the configured balance.",
            min=0.0,
        ),
    ] = None,
    risk: Annotated[
        float | None,
        typer.Option(
            "--risk",
            "-r",
            help=(
                "Risk fraction for this trade, for example 0.015 for 1.5%. "
                "Defaults to the conviction-scaled value inside the band "
                "RiskConfig sets. A value outside that band is clamped to it "
                "and the ticket says so."
            ),
            # The floor is a sanity check: a negative fraction is nonsense,
            # not a policy. The band itself is not restated here. Typer
            # enforces min and max before --config is read, so a bound written
            # here cannot follow RiskConfig, and one that duplicated it
            # advertised a ceiling the run did not have once the operator
            # lowered theirs. `position_size` clamps to the configured band
            # and names both ends in a warning, which is the check that can
            # see the config.
            min=0.0,
        ),
    ] = None,
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            help=("Size the trade even inside a blackout window. Exits 3 without it."),
        ),
    ] = False,
    output_format: Annotated[
        OutputFormat,
        typer.Option("--format", help="Rendering: table, json or csv."),
    ] = OutputFormat.TABLE,
) -> None:
    """Size a proposed trade from its stop distance.

    This is the command used at the moment of the trade, so it takes the two
    numbers the trader has on the chart, entry and stop, and returns units, lots
    and the money at risk in the account currency. Entry and stop are named
    options rather than positional arguments on purpose: two bare numbers on a
    command line are easy to transpose, and a transposed stop silently doubles
    the risk.

    The risk fraction is derived from conviction inside the band `RiskConfig`
    holds and is clamped there. Anything the risk module flags, a stop tighter than the
    typical spread, exposure that collides with an open correlated position, a
    pair whose bias points the other way, comes back as a warning attached to
    the `fbe.types.PositionSize` rather than being silently applied.

    The ticket prints both risk figures and leads with
    `fbe.types.PositionSize.realised_risk_amount`, what the lot size actually
    exposes once it is rounded down to a whole step. On an account this small
    the rounding gap is routinely 10% or more, and the intended figure is the
    one that is never actually at risk.

    **The calendar's three answers reach the ticket as three outcomes.** Blocked
    without ``--force`` exits 3, which `docs/interfaces.md` defines as a guard
    rule refusing rather than an error. Clear sizes the trade and says clear.
    Unknown coverage prints which of the three reasons applies, per
    `fbe.calendar_guard.CoverageGap`, and when the coverage ends, and **exits
    0**: the owner's ruling on #24 fails open for a statistical release, and
    this is the warning path rather than a refusal. It is not exit 1 either.
    Exit 1 means the result should not be traded on, and a usable size carrying
    a caveat the reader can act on is not that.

    The fail-closed half of that ruling covers unknown coverage over a central
    bank rate decision, and it is not reachable today: deciding whether a gap
    hides a rate decision needs the scheduled-meeting calendars that reach past
    the weekly feed, and those do not exist. A rate decision the feed does show
    inside the fetched week is a plain ``event`` blocker and already refuses.
    What is unmarked is the gap past the horizon, and the daily routine's own
    calendar review is the backstop for it. `docs/risk-and-execution.md` section
    5 carries the policy and the interim rule, and issue #45 the reasoning.

    A trade entered on an unknown answer is recorded as one:
    `fbe.journal.BlackoutCheck.UNKNOWN` on the record, distinct from ``CLEAR``
    and from ``NOT_RUN``. That is what makes the override countable, and
    proposal #2's own falsification is that count.

    The portfolio limits are read from the journal, with no flag and no way to
    skip the read, and **all four report not performed on a live sizing run**.
    That is not a gap waiting to be filled in this function. It is what the
    journal is: a record of completed days, written from the broker's daily
    statement rather than by hand at entry, so it is complete up to the last
    statement and blind to the book this trade is being added to. Handing its
    open records to `fbe.risk.check_limits` would produce a count, and a count
    reads as knowledge of the book. Ruled on issue #46 with the owner's answer
    on how trades reach the journal.

    So this command resolves the journal from ``config.data.journal_dir``
    through `_journal_path`, passes it explicitly to `fbe.journal.load`, prints
    what the file holds, and passes ``None`` for the open book, for
    ``realised_pnl_today`` and for ``equity_peak``, which is `check_limits`'s
    vocabulary for not tracked. The dependency still runs one way: this layer
    reads the journal, `fbe.risk` never imports it.

    What the limits block on the ticket says, and why each part is there:

    * The journal path, how many open records the file holds, and when that file
      was last written. The write time is a fact about the file and **not a
      coverage date**: a file written this morning may hold a statement covering
      the day before yesterday. A count that is right for the days the statement
      covers is still not a count of what is open now, and the block says which
      of the two it is.
    * One line per limit, each reading clear, breached or not performed, with the
      reason on a not-performed line naming the input that was missing. Not
      performed is printed as not performed, never folded into clear, and it does
      not block the ticket or change the exit code: refusing on absence would
      refuse every trade today and the gate would be switched off within a week.
      See section 4 of ``docs/risk-and-execution.md``.
    * A breach exits 3, which ``docs/interfaces.md`` defines as a guard rule
      refusing rather than an error. ``--force`` covers the concurrent and
      correlated limits, which are about how many tickets can be managed at
      once, and does not cover the daily-loss and drawdown limits, which are the
      only rule protecting the account from a bad day. Ruled on issue #46. No
      breach is reachable until something supplies an input, which is the point
      above, and the ruling is here so that the first thing to supply one does
      not have to decide it.

    Missing and unreadable journals are different facts and print differently.
    An absent file is a fresh install with no trades: zero records, path named.
    A file that cannot be read or that holds a line `load` refuses to parse is a
    third answer again, **not known**, and the block says so rather than
    printing a zero.

    What would turn these limits on: something that reads the broker's daily
    statement into the journal. It is not built and is not this command's to
    build.

    **Where each input comes from.** The engine's view is read from the cache
    through `_engine_view`, the same run ``journal add`` attaches, so the ticket
    sizes against the view the trader was looking at. The calendar is read from
    the cache too. The spot rate is the one read that is not forced to the
    cache: section 8 of ``docs/risk-and-execution.md`` asks for the current
    rate, not this morning's, and the price cache keys each request by its date
    window, so a cache-only read would miss on most days. ``--offline`` still
    makes it cache only. Only the dollar rates the conversion route needs are
    read, and an account in the pair's quote currency needs none. A route that
    cannot be built raises `fbe.risk.MissingRateError` and exits 1 naming the
    rates it looked for: no rate into ZAR exists in this engine, so a rand
    account is refused here rather than sized at a guess.

    **The side is read from the stop.** A stop below the entry is a long and
    one above it a short. ``--direction``, when given, has to agree with that,
    because a disagreement is the transposed entry and stop this command's
    named options exist to catch, and sizing it would size a different trade.
    A side the engine does not hold is sized and printed as against the engine.

    **A pair the engine marks not tradeable is sized and warned about.** The
    view can rest on too little data to act on, and a ticket that printed only
    "engine agrees" would hide that at the moment it matters. The reasons
    `fbe.bias.blocking` keeps are printed as ``engine:not_tradeable``. The
    markers that block nothing are left to ``--format json``, because one of
    them rides every pair.

    **No conviction is no trade.** `risk_fraction_for` returns zero at
    `fbe.types.Conviction.NONE` and `position_size` would clamp that up to the
    band floor, turning "the engine has no view" into a small trade described
    as a clamp. So that case exits 1 unless the trader names a conviction or a
    ``--risk`` themselves.

    A size `fbe.risk.refusing` withholds, below the broker's minimum or on a
    zero stop, prints its ticket and exits 1: the smallest size the broker
    accepts would break the risk cap, which `docs/interfaces.md` gives that
    code.

    Args:
        ctx: Typer context carrying the effective config.
        pair: Pair in market convention.
        entry: Planned entry price.
        stop: Stop price.
        conviction: Optional conviction override.
        direction: Optional check on the side, which the stop decides.
        balance: Optional account balance override, in the account currency.
        risk: Optional risk fraction override, clamped to the configured band.
        force: Proceed despite an active blackout window. It applies to a
            window the guard could see. Unknown coverage does not refuse, so
            there is nothing for it to override there.
        output_format: table, json or csv.

    Raises:
        typer.BadParameter: On a pair outside the universe, an entry or stop
            that is not a finite positive price, a stop equal to the entry, a
            ``--direction`` the stop contradicts, or a ``--balance`` or
            ``--risk`` that is not a usable number.
        typer.Exit: `EXIT_BLOCKED` inside a news window without ``--force``,
            and on a breached limit ``--force`` does not cover.
            `EXIT_UNUSABLE` when the engine has no view, no conviction, no
            rate, when the configured balance or broker profile cannot be sized
            against, or when the size is refused.

    """
    config = _effective_config(ctx)
    _require_valid_config(config)
    normalised = pair.upper()
    _checked_journal_pair(normalised)
    side = _ticket_side(entry, stop, direction)
    if balance is not None and (not math.isfinite(balance) or balance <= 0.0):
        raise typer.BadParameter(
            f"--balance {balance} is not an amount a fraction can be taken of.",
            param_hint="--balance",
        )
    if risk is not None and not math.isfinite(risk):
        raise typer.BadParameter(
            f"--risk {risk} is not a fraction of the balance.", param_hint="--risk"
        )
    account = (
        config.risk
        if balance is None
        else replace(config.risk, account_balance=balance)
    )

    now = _now()
    calendar = _ticket_calendar(config, normalised, now)
    if calendar.state == "blocked" and not force:
        typer.echo(
            f"Refusing to size: {calendar.reason} puts {normalised} in a news "
            "window, and the plan says to stand aside around high-impact news."
        )
        typer.echo(
            f"Re-run after {to_sast(calendar.reopens):%H:%M %Z}, or pass --force if "
            "you are deliberately trading the event."
            if calendar.reopens is not None
            else "When the window closes is not known from the cached calendar. "
            "Pass --force if you are deliberately trading the event."
        )
        raise typer.Exit(EXIT_BLOCKED)

    engine, _ = _engine_view(config, normalised, now.date())
    held = engine.conviction if conviction is None else conviction
    if risk is None and held is Conviction.NONE:
        source = (
            f"The engine has no conviction on {normalised}"
            if conviction is None
            else f"{normalised} was given --conviction none"
        )
        typer.echo(
            f"{source}, which the ladder reads as no trade rather than as the "
            "smallest one. Pass a higher --conviction, or --risk, to size it on "
            "your own call.",
            err=True,
        )
        raise typer.Exit(EXIT_UNUSABLE)
    fraction = risk_fraction_for(held, config.risk) if risk is None else risk

    rates = _ticket_rates(config, normalised)
    try:
        sized = position_size(
            normalised, entry, stop, account, rates, config.broker, fraction
        )
        per_unit = pip_value(normalised, 1.0, account.account_currency, rates)
    except (MissingRateError, ValueError) as error:
        # The options were checked above, so a ValueError here is the config:
        # `Config.validate` does not check the balance or the lot step.
        typer.echo(f"Cannot size {normalised}: {error}", err=True)
        raise typer.Exit(EXIT_UNUSABLE) from error

    ticket = _Ticket(
        side=side,
        conviction=held,
        overridden=conviction is not None,
        engine=engine,
        size=sized,
        per_unit=per_unit,
        rates=rates,
        lot_step=config.broker.lot_step,
        calendar=calendar,
        limits=_ticket_limits(config, sized),
        force=force,
    )
    if output_format is OutputFormat.JSON:
        typer.echo(json.dumps(_ticket_payload(ticket), indent=2))
    elif output_format is OutputFormat.CSV:
        typer.echo(_ticket_csv(ticket), nl=False)
    else:
        typer.echo(_ticket_table(ticket))

    refused = refusing(sized.warnings)
    standing = tuple(
        check
        for check in ticket.limits.report.breached
        if not (force and check.limit in FORCE_COVERS)
    )
    if refused:
        typer.echo(
            "No trade: the size was refused. Skip it rather than take the "
            "broker's minimum, which would risk more than the band allows.",
            err=True,
        )
        raise typer.Exit(EXIT_UNUSABLE)
    if standing:
        names = ", ".join(check.limit for check in standing)
        typer.echo(
            f"Refusing: {names} breached. --force covers "
            f"{' and '.join(sorted(FORCE_COVERS))} only.",
            err=True,
        )
        raise typer.Exit(EXIT_BLOCKED)


FORCE_COVERS: frozenset[str] = frozenset({LIMIT_CONCURRENT, LIMIT_CORRELATED})
"""The limits ``fbe size --force`` overrides on a breach. Ruled on issue #46.

The concurrent and correlated limits are about how many tickets one person can
manage at once, which the trader can judge on the day. The daily-loss and
drawdown limits are the only rule protecting the account from a bad day, and
the moment they bind is the moment the trader's judgement is least to be
trusted, so no flag covers them.
"""


@dataclass(frozen=True, slots=True)
class _TicketCalendar:
    """The calendar's answer for the moment of the ticket.

    Attributes:
        state: ``"clear"``, ``"blocked"`` or ``"unknown"``, the three answers of
            `fbe.calendar_guard.is_blacked_out` as words.
        reason: The release that blocks, or the `CoverageGap` category and the
            time coverage ends for an unknown answer. ``None`` when clear.
        reopens: When a blocking window closes, in UTC, or ``None`` when clear,
            unknown, or not knowable from the cached week.
        global_events: Events with no single currency, a G20 summit for one,
            whose window holds the ticket. Named and never blocking, as ruled
            on #227: standing aside for one is the owner's judgement.

    """

    state: str
    reason: str | None
    reopens: datetime | None
    global_events: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _TicketLimits:
    """What the limits block says, and what it read.

    Attributes:
        basis: The lines describing the journal: its path, and either its write
            time and open count, or that it is absent, or that it could not be
            read.
        report: Every limit's outcome from `fbe.risk.check_limits`.

    """

    basis: tuple[str, ...]
    report: LimitReport


@dataclass(frozen=True, slots=True)
class _Ticket:
    """Everything one ``fbe size`` run prints, in every format.

    Attributes:
        side: The side the stop implies.
        conviction: The conviction sized on, the engine's or the override.
        overridden: Whether ``conviction`` came from ``--conviction``.
        engine: The engine's filtered row for the pair.
        size: The sized position. Money fields in the account currency.
        per_unit: One pip on one unit of the base, in the account currency.
        rates: The spot rates the conversion read, keyed by market-convention
            pair. Empty when the pair is quoted in the account currency.
        lot_step: The broker's lot step the size was rounded down to.
        calendar: The calendar's answer at the moment of the ticket.
        limits: The limits block.
        force: Whether ``--force`` was passed.

    """

    side: Direction
    conviction: Conviction
    overridden: bool
    engine: PairBias
    size: PositionSize
    per_unit: float
    rates: Mapping[str, float]
    lot_step: float
    calendar: _TicketCalendar
    limits: _TicketLimits
    force: bool


def _ticket_side(entry: float, stop: float, direction: Direction | None) -> Direction:
    """Read the side from where the stop sits, and check ``--direction`` against it.

    Args:
        entry: Planned entry price.
        stop: Stop price.
        direction: The ``--direction`` given, or ``None``.

    Returns:
        `Direction.LONG` for a stop below the entry, `Direction.SHORT` above.

    Raises:
        typer.BadParameter: On a price that is not finite and positive, a stop
            equal to the entry, or a ``--direction`` the stop contradicts.

    """
    for name, value in (("--entry", entry), ("--stop", stop)):
        if not math.isfinite(value) or value <= 0.0:
            raise typer.BadParameter(
                f"{name} {value} is not a finite positive price.", param_hint=name
            )
    if stop == entry:
        raise typer.BadParameter(
            f"--stop {stop} equals the entry, so there is no distance to size from.",
            param_hint="--stop",
        )
    side = Direction.LONG if stop < entry else Direction.SHORT
    if direction is not None and direction is not side:
        where = "below" if side is Direction.LONG else "above"
        raise typer.BadParameter(
            f"--direction {direction.value} contradicts the stop: a stop {where} "
            f"the entry is a {side.value}. If the entry and stop are swapped, "
            "swap them back; sizing it as given would size a different trade.",
            param_hint="--direction",
        )
    return side


def _ticket_calendar(config: Config, pair: str, now: datetime) -> _TicketCalendar:
    """Check the moment of the ticket against the cached news windows.

    Read from the cache, like the engine's view. A read that fails is carried
    into `CalendarCoverage` as a failed fetch, so `is_blacked_out` reports it as
    unknown under its own category rather than as a quiet week.

    Args:
        config: The effective config.
        pair: Six-character pair, upper case.
        now: The moment being sized, aware UTC.

    Returns:
        The three-way answer, with the reason and the reopening time.

    """
    base, quote = split_pair(pair)
    source = CalendarSource(replace(config.data, offline=True))
    try:
        events = tuple(
            source.events(
                [base, quote],
                now - WINDOW_LOOKAROUND,
                now + WINDOW_LOOKAROUND,
                min_impact=Impact.LOW.value,
            )
        )
    except SourceError as error:
        coverage = CalendarCoverage(
            events=(),
            covers_through=source.horizon(),
            fetch_ok=False,
            fetch_error=str(error),
        )
    else:
        coverage = CalendarCoverage(events=events, covers_through=source.horizon())
    blocked, reason = is_blacked_out(pair, now, coverage, config.data)
    named = global_events(now, coverage, config.data)
    if blocked is None:
        return _TicketCalendar("unknown", reason, None, named)
    if not blocked:
        return _TicketCalendar("clear", None, None, named)
    reopens = next_clear_time(pair, coverage, config.data, after=now)
    return _TicketCalendar("blocked", reason, reopens, named)


def _ticket_rates(config: Config, pair: str) -> dict[str, float]:
    """Read the dollar spot rates the conversion into the account currency needs.

    The route `fbe.risk.convert_rate` builds is at most two hops through
    `fbe.risk.CONVERSION_PIVOT`, so the rates it can use are the dollar pairs
    holding the quote currency or the account currency. Only those are read. A
    currency with no dollar pair, ZAR among them, reads nothing, and the
    conversion then raises `MissingRateError` by name.

    Args:
        config: The effective config. Its ``offline`` decides whether the read
            may reach the network.
        pair: Six-character pair, upper case.

    Returns:
        Rates keyed by market-convention pair, quote currency per unit of base.
        Empty when the pair is quoted in the account currency. A session with
        no fixing is left out rather than filled from an older one.

    Raises:
        typer.Exit: `EXIT_UNUSABLE` when a rate cannot be read, naming it.

    """
    _, quote = split_pair(pair)
    account = config.risk.account_currency.upper()
    if quote == account:
        return {}
    legs = {quote, account} - {CONVERSION_PIVOT}
    rates: dict[str, float] = {}
    source = PricesSource(config.data)
    try:
        for major in MAJORS:
            if not legs & {major[:3], major[3:]}:
                continue
            try:
                rate = source.spot(major)
            except SourceError as error:
                typer.echo(
                    f"Could not read the {major} rate the size needs: {error}",
                    err=True,
                )
                raise typer.Exit(EXIT_UNUSABLE) from error
            if rate is not None:
                rates[major] = rate
    finally:
        source.close()
    return rates


def _ticket_limits(config: Config, proposed: PositionSize) -> _TicketLimits:
    """Read the journal for the limits block, and run every limit.

    The open book, the day's realised profit and loss and the equity peak are
    all passed as not tracked, for the reason the `size` docstring gives: the
    journal is complete to the last statement and blind to the book this trade
    joins. What the file holds is printed, never counted against a limit.

    Args:
        config: The effective config, for the journal path and the ceilings.
        proposed: The sized position.

    Returns:
        The basis lines and the report. An absent journal is zero records with
        the path named; one that cannot be read is not known.

    """
    path = _journal_path(config)
    try:
        records = journal_module.load(path=path)
    except (OSError, ValueError) as error:
        basis: tuple[str, ...] = (
            f"journal {path} could not be read ({error}), so even the count "
            "for the days it covers is not known",
        )
    else:
        if not path.exists():
            basis = (
                f"journal {path} does not exist: 0 open records, a fresh "
                "install with no trades",
            )
        else:
            written = datetime.fromtimestamp(path.stat().st_mtime, UTC)
            count = sum(1 for record in records if record.closed_at is None)
            noun = "record" if count == 1 else "records"
            basis = (
                f"journal {path}, written {to_sast(written):%Y-%m-%d %H:%M %Z}",
                f"{count} open {noun} in the file, which is a count for the days "
                "the statement covers and not a count of what is open now",
            )
    return _TicketLimits(basis, check_limits(None, proposed, config.risk))


def _ticket_agreement(ticket: _Ticket) -> str:
    """Say how the side sized relates to the engine's, in a few words."""
    engine = ticket.engine.direction
    if engine is ticket.side:
        return "engine agrees"
    if engine is Direction.NEUTRAL:
        return "engine has no side"
    return f"against the engine, which is {engine.value}"


def _ticket_calendar_line(ticket: _Ticket) -> str:
    """Render the calendar's answer as one line of the ticket."""
    calendar = ticket.calendar
    if calendar.state == "clear":
        return "clear: no high-impact window on either leg"
    if calendar.state == "blocked":
        reopens = (
            f" It reopens at {to_sast(calendar.reopens):%H:%M %Z}."
            if calendar.reopens is not None
            else ""
        )
        return f"inside a news window, sized under --force: {calendar.reason}.{reopens}"
    return (
        f"unknown, {calendar.reason}. Not checked, not clear: check both legs "
        "by hand before trading."
    )


def _ticket_warnings(ticket: _Ticket) -> tuple[str, ...]:
    """Every warning on the ticket: the engine's, the calendar's, then the size's.

    The first two are not on `fbe.types.PositionSize.warnings` because
    `fbe.risk` sees neither the engine's row nor the calendar.
    """
    reasons = blocking(ticket.engine.blockers)
    engine = (f"engine:not_tradeable: {', '.join(reasons)}",) if reasons else ()
    return (
        *engine,
        *(f"event:global: {name}" for name in ticket.calendar.global_events),
        *ticket.size.warnings,
    )


def _ticket_table(ticket: _Ticket) -> str:
    """Render the ticket for the terminal, leading with what is really at risk."""
    sized = ticket.size
    money = sized.account_currency
    label = 17
    header = f"{sized.pair} {ticket.side.value}, {ticket.conviction.value} conviction"
    if ticket.overridden:
        header += f" (set by hand, engine says {ticket.engine.conviction.value})"
    rates = (
        ", ".join(f"{name} {rate:g}" for name, rate in ticket.rates.items())
        if ticket.rates
        else f"quoted in {money}, no conversion"
    )
    lines = [
        f"{header}, {_ticket_agreement(ticket)}",
        "",
        f"{'Balance':<{label}}{money} {sized.account_balance:,.2f}",
        f"{'Intended risk':<{label}}{sized.risk_fraction:.2%}  =  "
        f"{money} {sized.risk_amount:,.2f}",
        f"{'Stop distance':<{label}}{sized.stop_distance_pips:.1f} pips",
        f"{'Pip value':<{label}}{money} {ticket.per_unit:.6g} per unit  ({rates})",
        f"{'Lots':<{label}}{sized.lots:g}  ({sized.units:,.0f} units, rounded "
        f"down to the {ticket.lot_step:g} step)",
        f"{'At risk':<{label}}{money} {sized.realised_risk_amount:,.2f}  =  "
        f"{sized.realised_risk_fraction:.2%} of balance",
        f"{'Notional':<{label}}{money} {sized.notional:,.0f}",
        f"{'Calendar':<{label}}{_ticket_calendar_line(ticket)}",
        "",
        f"{'Limits':<{label}}{ticket.limits.basis[0]}",
        *(f"{'':<{label}}{line}" for line in ticket.limits.basis[1:]),
        *(
            f"  {check.limit:<26}{check.status.value:<15}{check.detail}"
            for check in ticket.limits.report.checks
        ),
    ]
    warnings = _ticket_warnings(ticket)
    if warnings:
        lines += ["", "Warnings", *(f"  {warning}" for warning in warnings)]
    return "\n".join(lines)


def _ticket_payload(ticket: _Ticket) -> dict[str, object]:
    """Return the ticket as plain data, the same figures the table prints."""
    calendar = ticket.calendar
    return {
        "pair": ticket.size.pair,
        "direction": ticket.side.value,
        "conviction": ticket.conviction.value,
        "conviction_overridden": ticket.overridden,
        "engine": {
            "direction": ticket.engine.direction.value,
            "conviction": ticket.engine.conviction.value,
            "spread": ticket.engine.spread,
            "tradeable": ticket.engine.tradeable,
            "blockers": list(ticket.engine.blockers),
        },
        "agrees_with_engine": ticket.engine.direction is ticket.side,
        "size": {
            **asdict(ticket.size),
            "realised_risk_fraction": ticket.size.realised_risk_fraction,
        },
        "pip_value_per_unit": ticket.per_unit,
        "rates": dict(ticket.rates),
        "calendar": {
            "state": calendar.state,
            "reason": calendar.reason,
            "reopens": None
            if calendar.reopens is None
            else calendar.reopens.isoformat(),
            "forced": ticket.force and calendar.state == "blocked",
            "global_events": list(calendar.global_events),
        },
        "limits": {
            "basis": list(ticket.limits.basis),
            "checks": [
                {
                    "limit": check.limit,
                    "status": check.status.value,
                    "detail": check.detail,
                }
                for check in ticket.limits.report.checks
            ],
        },
    }


def _ticket_csv(ticket: _Ticket) -> str:
    """Return the ticket as one CSV header and one row, for a spreadsheet."""
    sized = ticket.size
    report = ticket.limits.report
    row = {
        "pair": sized.pair,
        "direction": ticket.side.value,
        "conviction": ticket.conviction.value,
        "account_currency": sized.account_currency,
        "risk_fraction": sized.risk_fraction,
        "risk_amount": round(sized.risk_amount, 2),
        "realised_risk_amount": round(sized.realised_risk_amount, 2),
        "stop_distance_pips": round(sized.stop_distance_pips, 1),
        "units": sized.units,
        "lots": sized.lots,
        "notional": round(sized.notional, 2),
        "calendar": ticket.calendar.state,
        "calendar_reason": ticket.calendar.reason or "",
        "limits_breached": " ".join(check.limit for check in report.breached),
        "limits_not_performed": " ".join(check.limit for check in report.not_performed),
        "warnings": " | ".join(_ticket_warnings(ticket)),
    }
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=list(row), lineterminator="\n")
    writer.writeheader()
    writer.writerow(row)
    return buffer.getvalue()


@app.command(
    help=(
        "Render the full dated Markdown report into the reports directory, "
        "including the diff against the previous run. This is the audit "
        "trail."
    ),
)
def report(
    ctx: typer.Context,
    asof: Annotated[
        datetime | None,
        typer.Option(
            "--asof",
            formats=DATE_FORMATS,
            help="Point-in-time cutoff, YYYY-MM-DD. Defaults to today.",
        ),
    ] = None,
    out: Annotated[
        Path | None,
        typer.Option(
            "--out",
            "-o",
            help=(
                "Directory for the dated Markdown file and its JSON "
                "sidecar. Defaults to the configured reports directory, "
                "data/reports."
            ),
            file_okay=False,
        ),
    ] = None,
    compare: Annotated[
        str | None,
        typer.Option(
            "--compare",
            help=(
                "Baseline for the what-changed section: 'last' for the most "
                "recent report on disk, 'none' to skip it, or a path."
            ),
        ),
    ] = "last",
    stdout: Annotated[
        bool,
        typer.Option(
            "--stdout",
            help="Print the Markdown instead of writing a file.",
        ),
    ] = False,
) -> None:
    """Render the full dated Markdown report into the reports directory.

    The report is the audit trail. It carries the as-of date, the config digest
    that produced it, the full ranking, the pair matrix, the shortlist with its
    reasoning, the calendar, the data coverage and every warning, plus a diff
    against the previous run.

    Two files are written, sharing a stem: the Markdown for a reader and the
    JSON sidecar `fbe.report.load_report` reads back. Both or neither, because
    a Markdown without its sidecar leaves ``--compare last`` with nothing to
    read and nothing raising to say why.

    Args:
        ctx: Typer context carrying the effective config.
        asof: Point-in-time cutoff for observations.
        out: Output directory for both dated files.
        compare: Diff baseline, ``last``, ``none`` or a path.
        stdout: Print instead of writing.

    Like `score` and `bias`, this reads the cache and never the network. Every
    number on the page is read off the `fbe.types.BiasReport` written beside
    it, with one documented exception: the lower half of the pair matrix is 28
    mirrored cells, derived by `fbe.report._grid` at render time from the 28
    the run holds in market convention. Nothing else is computed here.

    Two sections of the report are thin today and say so rather than reading
    as empty. ``events`` is always empty because `fbe.calendar_guard` is
    scaffolded, and `fbe.pipeline.bias_notes` puts that in the warnings on
    every run. Each shortlist entry carries no size, because a size needs an
    entry and a stop from the chart, and the template points at ``fbe size``
    where one would go.

    Raises:
        typer.BadParameter: With exit code 2 when ``--asof`` is in the future,
            when ``scoring.lookback_years`` cannot produce a window, or when
            ``--compare`` names a path that does not exist. A missing baseline
            silently treated as no baseline would print a report whose
            what-changed section said "first run" on the hundredth.
        typer.Exit: With `EXIT_UNUSABLE` when `Config.validate` rejects the
            config, when the cache held nothing for the window, and when every
            currency came back at zero coverage, so a report of a run that
            scored nothing cannot read as a working engine with no opinions.
            None of the three writes a file: the report is the committed audit
            trail and it is also tomorrow's baseline, so a report of an outage
            becomes a fundamental move overnight, and one written under a
            config nobody validated cannot be recovered by re-running the date.
        TypeError: When an `fbe.types.Observation`'s free-form ``meta`` holds a
            value JSON has no type for, which today means an unquoted date in
            ``data/manual/*.yaml``. `fbe.report.write_report` refuses it rather
            than writing a report that will not read back, and the message
            names the path and the fix.

    """
    config = _effective_config(ctx)
    _require_valid_config(config)
    run_date = asof.date() if asof is not None else date.today()
    if run_date > date.today():
        raise typer.BadParameter(
            f"--asof {run_date} is in the future, so every series would be "
            "past its allowance and the report would record a run on no data",
            param_hint="--asof",
        )

    # Checked here, before anything runs, so an unusable setting exits 2 as an
    # argument error. `build_run` derives the same window again.
    try:
        lookback_start(run_date, config.scoring.lookback_years)
    except ValueError as error:
        raise typer.BadParameter(
            f"scoring.lookback_years is unusable: {error}",
            param_hint="--asof",
        ) from error

    out_dir = out if out is not None else config.data.reports_dir
    baseline_path = _baseline_path(compare, out_dir, run_date)

    try:
        run = build_run(config, run_date, read_calendar=_daily_calendar)
    except UnusableRunError as error:
        # Nothing is written. The report is the committed audit trail and it is
        # also tomorrow's baseline, so a report of an outage would become a
        # fundamental move overnight.
        typer.echo(str(error))
        raise typer.Exit(EXIT_UNUSABLE) from error

    baseline = (
        report_module.load_report(baseline_path) if baseline_path is not None else None
    )
    diff = report_module.diff_reports(baseline, run) if baseline is not None else None

    if stdout:
        typer.echo(report_module.render_report(run, diff=diff, config=config), nl=False)
        return

    markdown = report_module.write_report(run, out_dir, diff=diff, config=config)
    typer.echo(f"Wrote {markdown} ({markdown.stat().st_size / 1024:.1f} KB)")
    typer.echo(_compare_line(diff, baseline_path))


def _baseline_path(compare: str | None, out_dir: Path, run_date: date) -> Path | None:
    """Resolve ``--compare`` to the sidecar the diff reads, or to nothing.

    Args:
        compare: The option as given: ``last``, ``none``, or a path.
        out_dir: Where this run's reports are written, which is also where
            ``last`` looks.
        run_date: This run's as-of date.

    Returns:
        The baseline's path, or ``None`` for ``none`` and for ``last`` when the
        directory holds no earlier report.

        ``last`` excludes a report carrying this run's own date. A second run
        on one day would otherwise diff against its own earlier output and
        report the intraday change as the day's move.

    Raises:
        typer.BadParameter: When a path is given and its sidecar does not
            exist. Falling back to no baseline would print "no baseline report
            to compare against" on a run that asked for a specific one, which
            reads as a first run rather than as a typo. The sidecar is what is
            checked because it is what `fbe.report.load_report` opens; a
            Markdown whose sidecar is gone is not a baseline.

    """
    wanted = (compare or "last").strip()
    if wanted.lower() == "none":
        return None
    if wanted.lower() == "last":
        return report_module.latest_report(out_dir, before=run_date)
    # The sidecar, because that is the file `fbe.report.load_report` opens.
    # Checking the Markdown instead accepts a pair whose sidecar is missing
    # and then fails inside the read, which is a traceback rather than a
    # refusal naming the option.
    given = Path(wanted)
    if not given.with_suffix(".json").exists():
        raise typer.BadParameter(
            f"{given} does not exist, so there is nothing to compare against. "
            "Pass 'last' for the most recent report, or 'none' to skip the "
            "what-changed section.",
            param_hint="--compare",
        )
    return given


def _compare_line(diff: report_module.ReportDiff | None, baseline: Path | None) -> str:
    """One line saying what the what-changed section came out of.

    Args:
        diff: The diff that was rendered, or ``None``.
        baseline: The file it was computed against, or ``None``.

    Returns:
        A sentence naming the baseline and counting what moved, or a sentence
        saying there was none. Counted from `fbe.report.ReportDiff` rather than
        recomputed, so the line and the section under it cannot disagree.

        The counts hold on a digest change too, because the report withholds
        only the score table there and keeps the direction and conviction
        moves: a flip is a change in the story rather than a score movement.
        The withholding is said on this line as well, since a reader who
        stopped at the console would otherwise not know the table was cut.

    """
    if diff is None or baseline is None:
        return "No baseline report to compare against, so nothing is diffed."
    flips = sum(1 for change in diff.pairs if change.flipped)
    moves = len(diff.shortlist_added) + len(diff.shortlist_removed)
    line = (
        f"Compared against {baseline.name}: "
        f"{flips} direction {_plural('flip', flips)}, "
        f"{moves} shortlist {_plural('change', moves)}."
    )
    if diff.config_changed:
        line += (
            " The config digest changed, so the score deltas in that section "
            "are not comparable."
        )
    return line


def _plural(noun: str, count: int) -> str:
    """Return ``noun`` pluralised for ``count``, for a counted summary line."""
    return noun if count == 1 else f"{noun}s"


@app.command(
    help=(
        "Build the self-contained HTML dashboard: one file, no external "
        "assets, laid out for a phone during the session."
    ),
)
def dashboard(
    ctx: typer.Context,
    asof: Annotated[
        datetime | None,
        typer.Option(
            "--asof",
            formats=DATE_FORMATS,
            help=(
                "Render the report with this as-of date. Defaults to the "
                "latest report on disk, which on a normal morning is today's."
            ),
        ),
    ] = None,
    out: Annotated[
        Path | None,
        typer.Option(
            "--out",
            "-o",
            help=(
                "Output HTML file. Defaults to "
                "data/reports/dashboard-YYYY-MM-DD.html, dated by the report "
                "it renders rather than by today."
            ),
            dir_okay=False,
        ),
    ] = None,
    compare: Annotated[
        str | None,
        typer.Option(
            "--compare",
            help="Diff baseline, same values as report --compare.",
        ),
    ] = "last",
    open_after: Annotated[
        bool,
        typer.Option(
            "--open/--no-open",
            help="Open the file in the default browser when it is written.",
        ),
    ] = False,
) -> None:
    """Build the self-contained HTML dashboard.

    One file, no external assets, no network calls at view time. That constraint
    exists because the file is meant to be published and opened on a phone
    during the session, where a missing stylesheet or a blocked font request
    would leave the ranking unreadable at exactly the wrong moment. See
    `fbe.dashboard.build.build_dashboard` for the full constraint list.

    Renders a report that already exists and computes nothing itself. The
    committed Markdown and this page are then two views of one run rather than
    two readings of one date taken at different times, and only one of those
    can be the record.

    Args:
        ctx: Typer context carrying the effective config.
        asof: As-of date of the report to render. Without it, the latest report
            on disk, which on a normal morning is today's and before `report`
            has run is yesterday's. A page from this morning is worth more on a
            phone mid-session than a refusal saying today's run has not
            happened yet.
        out: Output HTML path. The default is dated by the report being
            rendered, not by today, so rendering an older run does not overwrite
            the current page.
        compare: Diff baseline, ``last``, ``none`` or a path. ``last`` means the
            run before the one being rendered rather than the newest on disk,
            so a backfilled run does not diff against its own successor and
            print every move backwards.
        open_after: Open the result in a browser.

    Raises:
        typer.Exit: `EXIT_UNUSABLE` when there is no report to render, and when
            the rendered page breaks a publishing constraint. Both are "it ran,
            and there is nothing here you should publish", which is what code 1
            means in ``docs/interfaces.md``. Neither is a usage error and
            neither is a guard rule refusing a trade, so neither is 2 or 3.

    """
    config = _effective_config(ctx)
    reports_dir = config.data.reports_dir
    sidecar = _report_to_render(reports_dir, asof.date() if asof else None)
    run = _loaded(sidecar)

    baseline_path = _baseline_path(compare, reports_dir, run.asof)
    baseline = _loaded(baseline_path) if baseline_path is not None else None
    diff = report_module.diff_reports(baseline, run) if baseline is not None else None

    target = (
        out if out is not None else reports_dir / DASHBOARD_FORMAT.format(asof=run.asof)
    )
    try:
        written = build_dashboard(run, target, diff=diff, config=config)
    except ValueError as error:
        # Printed rather than raised: whatever went wrong, the message is the
        # thing to act on and a traceback in front of it is noise. Almost
        # always the constraint violations; a run whose sidecar survived its
        # shape checks and still holds a pair twice reaches here too, and that
        # message names itself.
        typer.echo(str(error))
        raise typer.Exit(EXIT_UNUSABLE) from error
    except OSError as error:
        typer.echo(f"The page could not be written to {target}: {error}")
        raise typer.Exit(EXIT_UNUSABLE) from error

    typer.echo(f"Wrote {written} ({written.stat().st_size / 1024:.1f} KB)")
    typer.echo("Checked against the publishing constraints: no violations.")
    typer.echo(
        f"This is the run of {run.asof}, generated "
        f"{to_sast(run.generated_at):%Y-%m-%d %H:%M %Z}."
    )
    if run.config_digest and run.config_digest != config.digest():
        # The page is coloured on today's bands and the convictions on it were
        # graded under the ones in force when the run was written. A cell
        # coloured for one band and labelled with another is the state
        # `_View.heat` says cannot happen, and rendering an older run is how it
        # happens. Said rather than refused: the page is still the best record
        # of that day, and the reader needs to know which half is which.
        typer.echo(
            f"The config has changed since that run: it was scored under digest "
            f"{run.config_digest} and this page is coloured on {config.digest()}, "
            "so a cell's colour and the conviction beside it can disagree."
        )
    if open_after and not webbrowser.open(written.resolve().as_uri()):
        # Resolved because `Path.as_uri` refuses a relative path, and both
        # --out and the configured reports directory can be relative. The
        # page is already written at that point, so raising here would report
        # a failed build for a file that is on disk and correct.
        typer.echo("No browser could be opened, so the page is where it says.")


def _loaded(sidecar: Path) -> BiasReport:
    """Read a report back, or refuse with the reason on one line.

    Args:
        sidecar: A sidecar `fbe.report.latest_report` or `_report_to_render`
            already found on disk.

    Returns:
        The reconstructed run.

    Raises:
        typer.Exit: `EXIT_UNUSABLE` when the file cannot be read as a report,
            with the reason `fbe.report.load_report` gives. Existing and
            readable are different questions: a sidecar written by another
            version, hand-edited, or half-copied passes the first and fails the
            second, and this command's whole job is downstream of the answer.

    """
    try:
        return report_module.load_report(sidecar)
    except (ValueError, OSError) as error:
        typer.echo(f"{sidecar.name} cannot be read as a report: {error}")
        raise typer.Exit(EXIT_UNUSABLE) from error


def _report_to_render(reports_dir: Path, asof: date | None) -> Path:
    """Find the sidecar this run renders, or refuse and say what is missing.

    Args:
        reports_dir: The configured reports directory.
        asof: The as-of date asked for, or ``None`` for the latest on disk.

    Returns:
        Path to the sidecar, which is the file `fbe.report.load_report` reads.

    Raises:
        typer.Exit: `EXIT_UNUSABLE` when there is nothing to render, with a
            message naming the date or the directory and the command that fills
            it. Rendering an empty page instead would put a file on disk that
            opens, looks like a run, and describes one that never happened.

    """
    if asof is None:
        try:
            latest = report_module.latest_report(reports_dir)
        except ValueError as error:
            # `latest_report` is loud on purpose about a file that matches the
            # sidecar glob and carries no date, because skipping it quietly
            # makes the newest report depend on what else is in the directory.
            # Loud has to mean a message, not a traceback.
            typer.echo(f"{reports_dir} cannot be read for reports: {error}")
            raise typer.Exit(EXIT_UNUSABLE) from error
        if latest is not None:
            return latest
        typer.echo(
            f"No report to render: {reports_dir} holds none. Run fbe report to "
            "write one, then build the page from it."
        )
        raise typer.Exit(EXIT_UNUSABLE)
    named = reports_dir / report_module.SIDECAR_FORMAT.format(asof=asof)
    if named.exists():
        return named
    typer.echo(
        f"No report for {asof} in {reports_dir}, so there is nothing to render "
        f"for that date. Run fbe report --asof {asof} to write one, or drop "
        "--asof for the latest report on disk."
    )
    raise typer.Exit(EXIT_UNUSABLE)


@journal_app.command(
    "add",
    help=(
        "Record one trade in the journal. The day's bias, conviction and "
        "config digest for that pair are attached automatically."
    ),
)
def journal_add(
    ctx: typer.Context,
    pair: Annotated[
        str,
        typer.Argument(help="Pair in market convention, for example EURUSD."),
    ],
    direction: Annotated[
        Direction,
        typer.Option("--direction", "-d", help="Side taken on the base currency."),
    ],
    entry: Annotated[
        float,
        typer.Option("--entry", "-e", help="Fill price."),
    ],
    stop: Annotated[
        float,
        typer.Option("--stop", "-s", help="Stop price at entry."),
    ],
    exit_price: Annotated[
        float | None,
        typer.Option(
            "--exit",
            "-x",
            help="Exit price. Omit while the trade is still open.",
        ),
    ] = None,
    lots: Annotated[
        float | None,
        typer.Option(
            "--lots",
            help=(
                "Size actually traded, in lots. Required: the record's money "
                "figures come from it and there is no safe default."
            ),
        ),
    ] = None,
    opened_at: Annotated[
        datetime | None,
        typer.Option(
            "--opened",
            formats=DATE_FORMATS + ["%Y-%m-%d %H:%M"],
            help=(
                "When the trade was opened, read as UTC. Defaults to now. It "
                "also fixes the trade id a correction has to repeat, so pass "
                "it on the first add of a trade you may correct later."
            ),
        ),
    ] = None,
    closed_at: Annotated[
        datetime | None,
        typer.Option(
            "--closed",
            formats=DATE_FORMATS + ["%Y-%m-%d %H:%M"],
            help=(
                "When the trade was closed, read as UTC. Defaults to now, and "
                "only recorded when --exit is given."
            ),
        ),
    ] = None,
    setup: Annotated[
        str | None,
        typer.Option(
            "--setup",
            help=(
                "Technical setup taken, for example 'channel-low-bounce' or "
                "'trendline-break-retest'."
            ),
        ),
    ] = None,
    followed_plan: Annotated[
        bool,
        typer.Option(
            "--followed-plan/--broke-plan",
            help=(
                "Whether the trade obeyed the plan, independent of whether it "
                "made money. These are the two axes the review scores."
            ),
        ),
    ] = True,
    note: Annotated[
        str | None,
        typer.Option("--note", "-m", help="Free text for the lesson or context."),
    ] = None,
    tag: Annotated[
        list[str] | None,
        typer.Option("--tag", "-t", help="Labels for grouping in review."),
    ] = None,
    ticket: Annotated[
        str | None,
        typer.Option(
            "--ticket",
            help=(
                "The broker's ticket, used as the trade's ID. Without it the ID "
                "is the pair and the minute opened, which two trades in one "
                "minute share."
            ),
        ),
    ] = None,
    target: Annotated[
        float | None,
        typer.Option("--target", help="Take-profit level as planned."),
    ] = None,
) -> None:
    """Record one trade in the journal.

    The engine's bias for the pair on that date, its conviction and the config
    digest are attached automatically. That is the point: months later the
    journal should be able to answer whether the losing trades were the ones
    taken against the engine, the ones taken against the plan, or neither.

    R-multiples are recorded against the realised risk of the position rather
    than the intended risk, so the number the review reports is the one the
    account actually took.

    The trade id is derived rather than asked for: the pair and the minute the
    trade was opened. `docs/risk-and-execution.md` makes a correction an append
    carrying the same id, so two invocations describing one trade have to agree
    on it, and a trader who has to remember a string will not.

    Every money figure is recorded only when the account currency can be
    reached from the pair's quote currency. The engine has no source for a rate
    into ZAR, which is the owner's account: no G10 cross has a ZAR leg and
    nothing in `fbe.datasources.prices` or ``data/manual`` supplies USDZAR. On
    such a run the risk, the outcome and the R-multiple are all recorded as
    absent and the reason is printed, rather than a rate being assumed. A
    guessed conversion is the defect `fbe.risk.MissingRateError` exists to
    prevent, and it understates or overstates every money figure in the book by
    the same factor.

    Absent means ``None`` on all four fields and not ``0.0`` on the two that
    could carry it. A risk of zero is a real and different fact, and the Phase
    6 revenge rule compares one trade's ``risk_amount`` against another's, so a
    book of zeros would rank every unpriced trade as the smallest trade taken
    and report the escalation backwards. This is the rule
    ``docs/decisions/0002-representing-not-known.md`` states generally.

    Args:
        ctx: Typer context carrying the effective config.
        pair: Pair in market convention.
        direction: Side taken on the base currency.
        entry: Fill price.
        stop: Stop price at entry.
        exit_price: Exit price, omitted while open.
        lots: Size traded.
        opened_at: Open timestamp, defaults to now.
        closed_at: Exit fill time, defaults to now and recorded only when
            ``exit_price`` is given. It is an option rather than the wall clock
            because the Phase 6 revenge rule measures from one trade's close to
            the next one's open, and a Friday close written up on Monday would
            both hide the sequences that rule looks for and manufacture new
            ones.
        setup: Technical setup label.
        followed_plan: Whether the trade obeyed the plan.
        note: Free text.
        tag: Labels for grouping.
        ticket: The broker's ticket, used as the trade's ID when given (#348).
            Without it the ID is ``{pair}-{opened:%Y%m%dT%H%M}``, which two
            trades opened in one minute share, so the second overwrote the
            first.
        target: Take-profit level as planned, recorded as
            ``TradeRecord.target``.

    Raises:
        typer.BadParameter: On a pair outside the universe, a stop equal to the
            entry, or a size that is missing or not positive. Each writes
            nothing: a journal half-written is worse than one line short,
            because the trader believes the trade is in it.
        typer.Exit: With `EXIT_UNUSABLE` when the write fails or the chain has
            no row for the pair.

    """
    config = _effective_config(ctx)
    _require_valid_config(config)
    _add_trade(
        config,
        pair=pair,
        direction=direction,
        entry=entry,
        stop=stop,
        exit_price=exit_price,
        lots=lots,
        opened_at=opened_at,
        closed_at=closed_at,
        setup=setup,
        followed_plan=followed_plan,
        note=note,
        tag=tag,
        ticket=ticket,
        target=target,
    )


def _add_trade(
    config: Config,
    *,
    pair: str,
    direction: Direction,
    entry: float,
    stop: float,
    exit_price: float | None,
    lots: float | None,
    opened_at: datetime | None,
    closed_at: datetime | None,
    setup: str | None,
    followed_plan: bool,
    note: str | None,
    tag: list[str] | None,
    ticket: str | None,
    target: float | None,
) -> None:
    """Validate and record one trade, for both ``journal add`` and ``import``.

    One path, so an imported trade carries everything a hand-entered one does:
    the same refusals, the bias snapshot at entry, the entry-time news check
    and the account currency (#348). The arguments are `journal_add`'s, which
    documents each.

    The config is validated by the calling command, before anything is asked
    or computed.

    Raises:
        typer.BadParameter: As `journal_add` documents.
        typer.Exit: As `journal_add` documents.

    """
    journal_path = _journal_path(config)
    if not journal_path.parent.is_dir():
        # Refused rather than created. `journal.append` would make the
        # directory, and a journal_dir left pointing at the old place after the
        # data tree moved would then start an empty journal there while the real
        # history sat somewhere nothing reads (#328).
        typer.echo(
            f"The journal directory {journal_path.parent} does not exist, so "
            "nothing was written. Point data.journal_dir at the folder that "
            "holds trades.jsonl, or create it if this is a new journal.",
            err=True,
        )
        raise typer.Exit(EXIT_UNUSABLE)
    normalised = pair.upper()
    _checked_journal_pair(normalised)
    if direction is Direction.NEUTRAL:
        raise typer.BadParameter(
            "--direction neutral is the engine's way of saying it has no side, "
            "not a side an account can hold. Recorded, the outcome would be "
            "priced as a short and a long position would come back with its "
            "profit and loss sign inverted at full magnitude.",
            param_hint="--direction",
        )
    for name, value in (("--entry", entry), ("--stop", stop), ("--exit", exit_price)):
        if value is not None and not math.isfinite(value):
            raise typer.BadParameter(
                f"{name} {value} is not a finite price. A NaN compares unequal "
                "to itself, so it slips past the stop check below, and every "
                "money figure derived from it is a NaN that the journal cannot "
                "even write.",
                param_hint=name,
            )
    if stop == entry:
        raise typer.BadParameter(
            f"--stop {stop} equals the entry, so the trade risks nothing and "
            "every R-multiple computed from it would divide by zero.",
            param_hint="--stop",
        )
    if lots is not None and not math.isfinite(lots):
        raise typer.BadParameter(
            f"--lots {lots} is not a finite size.",
            param_hint="--lots",
        )
    if lots is None or lots <= 0.0:
        raise typer.BadParameter(
            "--lots is the size the account actually took, and the record's "
            "money figures are derived from it. Sizing it here instead would "
            "record a position the account did not hold, which is the one "
            "thing the journal must not do.",
            param_hint="--lots",
        )

    if config.risk.account_balance <= 0.0:
        typer.echo(
            f"The configured account balance is "
            f"{config.risk.account_balance}, so the fraction of it this trade "
            "risks cannot be computed and the record would carry a division "
            "by zero or a negative share. Set risk.account_balance. Nothing "
            "was written.",
            err=True,
        )
        raise typer.Exit(EXIT_UNUSABLE)

    moment = _opened_moment(opened_at)
    trade_id = ticket or f"{normalised}-{moment:%Y%m%dT%H%M}"
    view = _entry_view(config, normalised, direction, moment.date(), trade_id)
    if view.blackout_check is None:
        blackout_check, blackout_notice = _entry_blackout(config, normalised, moment)
    else:
        blackout_check, blackout_notice = view.blackout_check, None
    units = lots * config.broker.contract_size
    risk_amount, outcome, absence = _realised_money(
        config, normalised, entry, stop, exit_price, direction, units
    )

    record = TradeRecord(
        trade_id=trade_id,
        pair=normalised,
        direction=direction,
        opened_at=moment,
        entry=entry,
        stop=stop,
        target=target,
        units=units,
        lots=lots,
        risk_amount=risk_amount,
        risk_fraction=(
            None if risk_amount is None else risk_amount / config.risk.account_balance
        ),
        account_balance_at_entry=config.risk.account_balance,
        conviction=view.conviction,
        base_score=view.base_score,
        quote_score=view.quote_score,
        spread_score=view.spread_score,
        config_digest=view.config_digest,
        base_pillars=view.base_pillars,
        quote_pillars=view.quote_pillars,
        account_currency=config.risk.account_currency,
        closed_at=_closed_moment(closed_at, exit_price),
        exit_price=exit_price,
        outcome_zar=outcome,
        r_multiple=(
            outcome / risk_amount if outcome is not None and risk_amount else None
        ),
        setup=setup or "",
        agreed_with_bias=view.agreed_with_bias,
        followed_plan=followed_plan,
        broker=config.broker.name,
        notes=note or "",
        tags=tuple(tag or ()),
        blackout_check=blackout_check,
    )

    try:
        journal_module.append(record, journal_path)
    except OSError as error:
        # Never swallowed. A trade that was taken and not recorded is
        # discovered at the review, by which time the entry price and the
        # reasoning behind it are gone.
        typer.echo(f"Could not write the journal: {error}", err=True)
        raise typer.Exit(EXIT_UNUSABLE) from error

    _render_journal_add(
        record,
        view,
        absence,
        risk_fraction_for(record.conviction, config.risk) * config.risk.account_balance,
    )
    if blackout_notice is not None:
        typer.echo(blackout_notice)


@journal_app.command(
    "import",
    help=(
        "Read the broker's open-positions export into the journal, asking only "
        "for each trade's stop loss and, optionally, its take profit."
    ),
)
def journal_import(
    ctx: typer.Context,
    path: Annotated[
        Path,
        typer.Argument(help="The open-positions CSV downloaded from the broker."),
    ],
) -> None:
    """Record every position in a broker export, asking only for the stop.

    The owner places trades by hand, and the export carries the ticket, open
    time, side, size, symbol and entry, but not the stop loss or take profit.
    So this reads the file and asks for those, one trade at a time, then
    records each through `_add_trade`, the same path as ``journal add`` (#347,
    #348). The ticket is the trade's ID, so a trade already in the journal is
    skipped and the command is safe to run on each new download. Enter at the
    stop prompt skips a trade, to be finished on a later run.

    Imported trades are recorded as having followed the plan, as ``journal
    add`` assumes by default. A plan break is recorded with ``journal add
    --ticket <ticket> --broke-plan`` and the same details.

    Args:
        ctx: Typer context carrying the effective config.
        path: The export.

    Raises:
        typer.Exit: With `EXIT_UNUSABLE` when the file is not an open-positions
            export or the journal cannot be read, before anything is asked.

    """
    config = _effective_config(ctx)
    _require_valid_config(config)
    try:
        positions = read_open_positions(path)
    except (OSError, ExportFormatError) as error:
        typer.echo(f"Could not import {path}: {error}", err=True)
        raise typer.Exit(EXIT_UNUSABLE) from error
    try:
        recorded = {
            record.trade_id
            for record in journal_module.load(path=_journal_path(config))
        }
    except (OSError, ValueError) as error:
        typer.echo(f"The journal could not be read: {error}", err=True)
        raise typer.Exit(EXIT_UNUSABLE) from error
    waiting = [position for position in positions if position.ticket not in recorded]
    noun = "position" if len(positions) == 1 else "positions"
    typer.echo(
        f"{len(positions)} open {noun} in the file, "
        f"{len(positions) - len(waiting)} already in the journal."
    )
    for position in waiting:
        typer.echo("")
        typer.echo(
            f"{position.pair} {_IMPORT_SIDES[position.direction]} {position.lots} "
            f"at {position.entry}, ticket {position.ticket}, opened "
            f"{to_sast(position.opened_at):%Y-%m-%d %H:%M %Z}"
        )
        stop = _ask_stop(position)
        if stop is None:
            typer.echo("  Skipped. It will be asked again on the next import.")
            continue
        typer.echo(f"  {_import_risk(config, position, stop)}")
        target = _ask_price("  Take profit (optional): ")
        _add_trade(
            config,
            pair=position.pair,
            direction=position.direction,
            entry=position.entry,
            stop=stop,
            exit_price=None,
            lots=position.lots,
            opened_at=position.opened_at,
            closed_at=None,
            setup=None,
            followed_plan=True,
            note=None,
            tag=None,
            ticket=position.ticket,
            target=target,
        )


_IMPORT_SIDES: dict[Direction, str] = {Direction.LONG: "buy", Direction.SHORT: "sell"}
"""The broker's words for the two sides, so the prompt reads like the platform."""


def _ask_price(prompt: str) -> float | None:
    """Ask for a price until one is given or the answer is left empty.

    Returns:
        The price, or ``None`` for an empty answer.

    """
    while True:
        answer = typer.prompt(prompt, default="", show_default=False, prompt_suffix="")
        if not answer.strip():
            return None
        try:
            value = float(answer)
        except ValueError:
            typer.echo(f"  {answer!r} is not a price. Try again, or press Enter.")
            continue
        if math.isfinite(value) and value > 0.0:
            return value
        typer.echo(f"  {answer!r} is not a positive price. Try again.")


def _ask_stop(position: ExportedPosition) -> float | None:
    """Ask for a position's stop, refusing one on the wrong side of the entry.

    A long's stop is below its entry and a short's above. A stop on the other
    side is a slip, and recorded it would make the trade's risk and every
    R-multiple wrong, so it is refused and asked again.

    Returns:
        The stop, or ``None`` when the answer is left empty, which skips the
        trade.

    """
    while True:
        stop = _ask_price("  Stop loss (Enter to skip this trade): ")
        if stop is None:
            return None
        if position.direction is Direction.LONG and stop >= position.entry:
            typer.echo("  A buy's stop is below the entry. Try again.")
            continue
        if position.direction is Direction.SHORT and stop <= position.entry:
            typer.echo("  A sell's stop is above the entry. Try again.")
            continue
        return stop


def _import_risk(config: Config, position: ExportedPosition, stop: float) -> str:
    """Say what a stop risks, so a mistyped one is visible before it is saved.

    Returns:
        ``"1R = <pips> pips"``, and when the conversion to the account currency
        is in the cache, what that is in the account currency and as a share of
        the balance. The amount is `_realised_money`'s, the same figure the
        record will carry.

    """
    pips = abs(position.entry - stop) / pip_size(position.pair)
    risk_amount, _, _ = _realised_money(
        config,
        position.pair,
        position.entry,
        stop,
        None,
        position.direction,
        position.lots * config.broker.contract_size,
    )
    line = f"1R = {pips:.1f} pips"
    if risk_amount is None:
        return f"{line}. The amount it risks is not known from the cache."
    share = risk_amount / config.risk.account_balance
    return (
        f"{line}, {config.risk.account_currency} {risk_amount:.2f}, "
        f"{share:.1%} of the balance."
    )


def _journal_path(config: Config) -> Path:
    """Return the journal file the running config names.

    Every command that reads or writes the journal resolves it here, from
    ``config.data.journal_dir``, so moving the data tree through config moves
    the journal with the other three directories (#328).

    Args:
        config: The effective config.

    Returns:
        ``journal_dir / trades.jsonl``. Whether it exists is the caller's to
        check: absent means a fresh install to ``doctor`` and ``evaluate``, and a
        wrong location to ``journal add``.

    """
    return config.data.journal_dir / journal_module.JOURNAL_FILENAME


def _entry_blackout(
    config: Config, pair: str, moment: datetime
) -> tuple[BlackoutCheck, str | None]:
    """Check a recorded entry time against the news windows.

    The owner's rule is to avoid placing a trade inside a high-impact release
    window. The morning report lists the windows and blocks nothing (#335);
    this is the check at the moment the trade was placed (#336). It records,
    never refuses: the journal says what happened.

    Read from the cache only, as the rest of ``journal add`` is. The feed holds
    the current week, so an entry earlier than the first release in the cached
    week is a trade from a week the cache does not have: unknown, never clear.
    The upper bound is `fbe.calendar_guard.coverage_gap`'s, through
    `is_blacked_out`.

    Args:
        config: The effective config.
        pair: Six-character pair, upper case.
        moment: The entry time, aware UTC.

    Returns:
        ``(state, notice)``. ``CLEAR`` with no notice. ``INSIDE_WINDOW`` with a
        notice naming the release and, from `next_clear_time`, when the window
        reopened. ``UNKNOWN`` with a notice saying why the entry could not be
        checked.

    """
    source = CalendarSource(replace(config.data, offline=True))
    try:
        week = tuple(
            source.events(
                list(G10),
                moment - timedelta(days=8),
                moment + timedelta(days=8),
                min_impact=Impact.LOW.value,
            )
        )
    except SourceError as error:
        return BlackoutCheck.UNKNOWN, (
            f"Calendar not read ({error}), so the entry time was not checked "
            "against the news windows. Recorded as unknown."
        )
    earliest = min((event.scheduled_for for event in week), default=None)
    if earliest is None or moment < earliest:
        return BlackoutCheck.UNKNOWN, (
            "The cached calendar does not reach back to the entry time, so it "
            "was not checked against the news windows. Recorded as unknown."
        )
    coverage = CalendarCoverage(events=week, covers_through=source.horizon())
    blocked, reason = is_blacked_out(pair, moment, coverage, config.data)
    if blocked is None:
        return BlackoutCheck.UNKNOWN, (
            f"The entry time could not be checked against the news windows "
            f"({reason}). Recorded as unknown."
        )
    if not blocked:
        return BlackoutCheck.CLEAR, None
    reopened = next_clear_time(pair, coverage, config.data, after=moment)
    when = (
        f"The window reopened at {to_sast(reopened):%H:%M %Z}."
        if reopened is not None
        else "When the window reopened is not known from the cached calendar."
    )
    return BlackoutCheck.INSIDE_WINDOW, (
        f"Entered inside a news window: {reason}. {when} Recorded, not refused."
    )


def _checked_journal_pair(pair: str) -> tuple[str, str]:
    """Refuse a pair the universe does not hold, before anything is written.

    Args:
        pair: The pair as typed, already uppercased.

    Returns:
        ``(base, quote)``.

    Raises:
        typer.BadParameter: If it is not six characters or either leg is
            outside `fbe.universe.G10`. `split_pair` checks length only, so one
            mistyped character splits as cleanly as a real pair and would be
            journalled as a trade on a currency that does not exist.

    """
    try:
        base, quote = split_pair(pair)
    except ValueError as error:
        raise typer.BadParameter(str(error), param_hint="PAIR") from error
    for leg in (base, quote):
        if leg not in G10:
            raise typer.BadParameter(
                f"{pair!r} has a leg {leg!r} that is not a G10 currency, so "
                "the engine has no score for it and the record would carry a "
                "bias for a pair the model never built.",
                param_hint="PAIR",
            )
    return base, quote


def _opened_moment(opened_at: datetime | None) -> datetime:
    """Resolve the open timestamp into an aware instant in UTC.

    Args:
        opened_at: What the caller passed, or ``None`` for now.

    Returns:
        An aware UTC datetime. A naive value from the parser is read as UTC,
        which is what every other timestamp in the journal means, and
        `fbe.journal.append` refuses a naive one outright. The owner trades
        from SAST, so a bare ``09:00`` is recorded as 09:00 UTC and not 07:00
        UTC. The help text on ``--opened`` says so, because the alternative is
        a record two hours out with nothing on screen to suggest it.

        The offset branch cannot fire from the CLI today: `DATE_FORMATS` plus
        ``%Y-%m-%d %H:%M`` parse no offset, so the parser only ever hands this
        a naive value. It is kept because adding one format to that list would
        otherwise start recording the wrong instant, silently, in the one field
        every other record is ordered against.

    """
    if opened_at is None:
        return datetime.now(UTC)
    if opened_at.tzinfo is None:
        return opened_at.replace(tzinfo=UTC)
    return opened_at.astimezone(UTC)


@dataclass(frozen=True, slots=True)
class _EntryView:
    """The bias snapshot one record carries, and where it came from.

    Attributes:
        conviction: The engine's conviction at entry.
        base_score: Composite of the base currency at entry.
        quote_score: Composite of the quote currency at entry.
        spread_score: ``base_score - quote_score``.
        base_pillars: Seven pillar scores for the base leg, on the ``-3..+3``
            band. Empty when the run scored nothing for that currency.
        quote_pillars: The same for the quote leg.
        config_digest: The digest the snapshot was produced under.
        agreed_with_bias: Whether the direction taken matched the engine's.
        direction: The engine's own side at entry, or ``None`` when this view
            was carried forward from a record rather than computed, because
            `fbe.journal.TradeRecord` does not store it. Only the rendering
            reads it, and it prints the side only when it has one rather than
            guessing from the sign of the spread.

    Carried forward on a correction rather than recomputed. `journal.load`
    keeps the last line per id, so a second add is what survives, and
    recomputing here would make the surviving record's bias the chain's view at
    close time. `TradeRecord.conviction` is specified as the conviction at
    entry and is the field the whole ladder is evaluated on, so a close
    appended three days later would rebucket the trade under whatever the
    cache says now.

    """

    conviction: Conviction
    base_score: float
    quote_score: float
    spread_score: float
    base_pillars: Mapping[PillarName, float]
    quote_pillars: Mapping[PillarName, float]
    config_digest: str
    agreed_with_bias: bool
    direction: Direction | None
    blackout_check: BlackoutCheck | None = None


def _entry_view(
    config: Config,
    pair: str,
    direction: Direction,
    run_date: date,
    trade_id: str,
) -> _EntryView:
    """Attach the engine's view, from the entry record when there is one.

    Args:
        config: The effective config.
        pair: Pair in market convention.
        direction: The side the caller says was taken.
        run_date: The date the trade was opened.
        trade_id: The id this add will write under.

    Returns:
        The snapshot to record. Computed from the chain on a first add, and
        read off the existing record on a correction.

    Raises:
        typer.BadParameter: On a correction that changes the direction. The
            engine's own side is not on the record, only whether the trade
            agreed with it, so a correction that swaps the side cannot say
            whether the new one agrees. Recomputing the chain to find out would
            answer with today's view of the pair rather than the entry's, which
            is the whole failure this function exists to prevent. Storing the
            engine's direction on the record would lift the restriction and is
            raised on the issue rather than taken here.
        typer.Exit: `EXIT_UNUSABLE` when the journal exists and cannot be read,
            because then this add cannot tell a correction from a first entry,
            and guessing the first would silently overwrite a snapshot. Also
            whatever `_engine_view` raises on a first add.

    """
    try:
        existing = {
            record.trade_id: record
            for record in journal_module.load(path=_journal_path(config))
        }.get(trade_id)
    except (OSError, ValueError) as error:
        typer.echo(
            f"The journal could not be read: {error} Until it can, an add "
            "cannot tell whether it is correcting a trade already in the book, "
            "and recording it as new would overwrite that trade's bias with "
            "today's. Nothing was written.",
            err=True,
        )
        raise typer.Exit(EXIT_UNUSABLE) from error

    if existing is not None:
        if existing.direction is not direction:
            raise typer.BadParameter(
                f"{trade_id} is already in the journal as a "
                f"{existing.direction.value}, and a correction carries the "
                "bias recorded at entry rather than recomputing it. The "
                "engine's own side is not on the record, so this add cannot "
                "say whether a "
                f"{direction.value} agreed with it. Record the corrected trade "
                "under a different --opened minute, or edit the line by hand.",
                param_hint="--direction",
            )
        return _EntryView(
            conviction=existing.conviction,
            base_score=existing.base_score,
            quote_score=existing.quote_score,
            spread_score=existing.spread_score,
            base_pillars=existing.base_pillars,
            quote_pillars=existing.quote_pillars,
            config_digest=existing.config_digest,
            agreed_with_bias=existing.agreed_with_bias,
            direction=None,
            # Carried for the reason the bias is: a close appended days later
            # must not recheck the entry against a different week (#336).
            blackout_check=existing.blackout_check,
        )

    base, quote = split_pair(pair)
    row, scores = _engine_view(config, pair, run_date)
    return _EntryView(
        conviction=row.conviction,
        base_score=row.base_score,
        quote_score=row.quote_score,
        spread_score=row.spread,
        base_pillars=_pillar_snapshot(scores, base),
        quote_pillars=_pillar_snapshot(scores, quote),
        config_digest=config.digest(),
        agreed_with_bias=direction is row.direction,
        direction=row.direction,
    )


def _closed_moment(
    closed_at: datetime | None, exit_price: float | None
) -> datetime | None:
    """Resolve the exit fill time, or say the trade is still open.

    Args:
        closed_at: What the caller passed, or ``None`` for now.
        exit_price: The exit fill, or ``None`` while the trade is open.

    Returns:
        ``None`` while the trade is open, so that `fbe.journal.load` and the
        review agree on what open means, and otherwise an aware UTC instant
        read the same way `_opened_moment` reads ``--opened``.

    """
    if exit_price is None:
        return None
    return _opened_moment(closed_at)


def _engine_view(
    config: Config, pair: str, run_date: date
) -> tuple[PairBias, Mapping[str, CurrencyScore]]:
    """Run the chain for one date and return its row for this pair.

    Args:
        config: The effective config.
        pair: Pair in market convention.
        run_date: The date the trade was opened.

    Returns:
        The chain's view of that date as the current cache reports it, filtered
        the way `bias` filters it, and the composite scores the run produced,
        keyed by currency. The scores are returned rather than recomputed by
        the caller because the pillar snapshot on the record comes from them,
        and running the chain twice for one trade could produce two different
        views if the cache rolled over between the calls.

        It is the view of that date and not the view the trader saw on it.
        `collect` takes no vintage, so the sources serve their current
        revisions, and the cross-sectional normalisation runs over whatever the
        cache holds now. For a trade recorded the same session the two are the
        same run. For a backfilled ``--opened`` they are not, and nothing here
        can recover the earlier one: `CLAUDE.md` gives the same argument for
        committing ``data/reports/``.

    Raises:
        typer.Exit: `EXIT_UNUSABLE` when the cache held nothing for the window,
            when every currency scored on nothing, when a leg of the pair has
            no score, or when the chain produced no row for the pair. All four
            leave the journal untouched.

    Reads the cache and never the network, for the reason `bias` gives at the
    same call: a rolled-over TTL refetching mid-session would let the journal
    record a different view from the one the trader was looking at.

    The two collapse checks are the ones `bias` and `report` already make, and
    they matter more here than in either. `score` and `bias` print their rows
    and exit 1, so the absence is on screen next to the zeros. This command
    writes a line to an append-only file instead. A run on an empty cache
    scores every currency at zero, `build_pair_biases` still returns all 28
    rows, and the record lands with a composite of zero on both legs, seven
    zeroed pillars each, a conviction of none and ``agreed_with_bias`` false on
    any real direction. Nothing about it looks wrong afterwards, and the
    discipline split that counts trades taken against the engine is poisoned in
    the direction that blames the trader.

    """
    start = lookback_start(run_date, config.scoring.lookback_years)
    result = collect(
        replace(config.data, offline=True),
        start=start,
        end=run_date,
        sources=ALL_SOURCES,
    )
    if not result.usable:
        typer.echo(
            f"No observations in the cache for the window ending {run_date}, "
            "so the engine has no view to attach and the record would carry a "
            "fabricated one. Run fbe refresh to fill it, or fbe doctor to find "
            "out why it is empty. Nothing was written.",
            err=True,
        )
        raise typer.Exit(EXIT_UNUSABLE)

    scores = score_currencies(
        result.observations,
        default_pillars(config.scoring),
        config.scoring,
        run_date,
    )
    if coverage_collapsed(scores):
        typer.echo(
            f"Every currency scored on no data for {run_date}, so every "
            "composite is zero and every spread is a difference between two "
            "zeros. Recorded, that reads as an engine with no view rather than "
            "as an outage. Nothing was written.",
            err=True,
        )
        raise typer.Exit(EXIT_UNUSABLE)

    by_currency = {score.currency: score for score in scores}
    try:
        rows = build_pair_biases(scores, config, run_date)
    except KeyError as error:
        # Raised when a leg of some pair has no CurrencyScore at all, which is
        # a thinner failure than a collapse and would otherwise leave the
        # command with a traceback where its Raises section promises an exit.
        typer.echo(
            f"The chain could not build its rows for {run_date}: {error}. "
            "Nothing was written.",
            err=True,
        )
        raise typer.Exit(EXIT_UNUSABLE) from error
    for row in rows:
        if row.pair == pair:
            return apply_filters(row, by_currency, config, run_date), by_currency
    typer.echo(
        f"The engine produced no row for {pair} on {run_date}, so the trade "
        "would be recorded with no view attached, which is the one thing this "
        "command is for. Run fbe refresh to fill the cache.",
        err=True,
    )
    raise typer.Exit(EXIT_UNUSABLE)


def _pillar_snapshot(
    scores: Mapping[str, CurrencyScore], currency: str
) -> Mapping[PillarName, float]:
    """Flatten one currency's pillar scores into the map the record stores.

    Args:
        scores: The run's composite scores, keyed by currency.
        currency: The leg to snapshot.

    Returns:
        Each pillar the run produced for that currency, on the engine's
        ``-3..+3`` band, which is `fbe.types.PillarScore.score` rather than
        ``raw`` or ``z``. Empty when the run produced no score for the
        currency, which the caller records as it stands: an empty map says the
        chain had nothing for that leg, and inventing neutral values would say
        the opposite.

        That branch cannot be reached from `_engine_view` today, because
        `build_pair_biases` raises for a leg it has no score for and the caller
        turns that into an exit. It is kept because the alternative on the day
        the chain stops raising is seven zeros presented as a reading, which is
        the failure this function exists to avoid, and because a run whose
        coverage is zero for one currency is a different and quieter case that
        `_engine_view` does not refuse.

    `docs/risk-and-execution.md` puts these inside the part of the record that
    cannot be reconstructed later, alongside the composite. The composite is
    one number over seven, and a review asking why a losing trade was scored
    the way it was has to be able to see which pillar carried it. Revisions and
    a re-weighting both make that unanswerable from the series afterwards.

    """
    score = scores.get(currency)
    if score is None:
        return {}
    return {name: pillar.score for name, pillar in score.pillars.items()}


def _realised_money(
    config: Config,
    pair: str,
    entry: float,
    stop: float,
    exit_price: float | None,
    direction: Direction,
    units: float,
) -> tuple[float | None, float | None, str | None]:
    """Value the position in the account currency, or say why it could not be.

    Args:
        config: The effective config, for the account currency.
        pair: Pair in market convention.
        entry: Fill price.
        stop: Stop price at entry.
        exit_price: Exit price, or ``None`` while open.
        direction: Side taken on the base currency.
        units: Size in base-currency units.

    Returns:
        ``(realised_risk, outcome, absence)``. The risk is the money the stop
        exposes for the size actually traded, in the account currency, and is
        what `fbe.journal.TradeRecord.risk_amount` means: never the intended
        figure the ladder asked for, which the lot step has already moved. The
        outcome is ``None`` while the trade is open. ``absence`` is a sentence
        naming why the money could not be valued, and is ``None`` when it was.

    No rate table is supplied, so the only route that resolves is the identity
    one: an account denominated in the pair's quote currency. Everything else
    raises `fbe.risk.MissingRateError`, which is caught here and reported
    rather than defaulted. Guessing a rate is how a 1% risk became an 18% risk
    once already, and `fbe.risk` opens with that case.

    """
    try:
        per_pip = pip_value(pair, units, config.risk.account_currency, {})
    except MissingRateError as error:
        return None, None, str(error)
    stop_pips = abs(entry - stop) / pip_size(pair)
    risk = stop_pips * per_pip
    if exit_price is None:
        return risk, None, None
    moved = exit_price - entry if direction is Direction.LONG else entry - exit_price
    return risk, moved / pip_size(pair) * per_pip, None


def _render_journal_add(
    record: TradeRecord, view: _EntryView, absence: str | None, intended: float
) -> None:
    """Print what was recorded, and what the engine thought at the time.

    Args:
        record: The record just written.
        view: The engine's view at entry, computed on a first add and carried
            from the existing record on a correction. Its ``direction`` is
            ``None`` in the second case, and the line then names the conviction
            and the spread without a side rather than inferring one.
        absence: Why the money figures are missing, or ``None``.
        intended: Money the conviction ladder would have put at risk for this
            conviction, in the account currency, before the broker's lot step
            moved the size. Printed beside the realised figure so the gap the
            R-multiple turns on is visible at the desk rather than only in the
            spec. Zero at `fbe.types.Conviction.NONE`, where the ladder asks
            for no trade at all, and the comparison is then left out rather
            than printed as a target of nothing.

    The alignment line is the point of the command in one sentence, so it is
    printed rather than left for the review weeks later.

    The absence line names the risk as well as the outcome. Telling the trader
    the money is missing while writing a figure into the file would be the
    quieter half of the same defect: they would have no reason to look.

    """
    pips = abs(record.entry - record.stop) / pip_size(record.pair)
    typer.echo(
        f"Recorded {record.pair} {record.direction.value}, {record.lots} lots, "
        f"{pips:.1f} pip stop."
    )
    if record.risk_amount is None:
        typer.echo(
            f"No money figures: {absence or 'the position could not be valued.'} "
            "Risk, outcome and R are recorded as absent rather than with a "
            "guessed rate."
        )
    else:
        realised = (
            f"the realised risk of {record.account_currency} {record.risk_amount:.2f}"
        )
        if intended > 0.0:
            realised += f", not the intended {record.account_currency} {intended:.2f}"
        if record.outcome_zar is not None and record.r_multiple is not None:
            typer.echo(
                f"{record.account_currency} {record.outcome_zar:+.2f}, "
                f"{record.r_multiple:+.2f}R against {realised}."
            )
        else:
            typer.echo(f"Open, against {realised}.")
    alignment = "Aligned." if record.agreed_with_bias else "Against the bias."
    side = "" if view.direction is None else f"{view.direction.value}, "
    when = "that day" if view.direction is not None else "at entry, carried"
    typer.echo(
        f"Engine {when}: {side}"
        f"{view.conviction.value} conviction, spread {view.spread_score:+.2f}. "
        f"{alignment}"
    )


@journal_app.command(
    "review",
    help=(
        "Summarise journalled trades against the plan and the engine: which "
        "followed the plan, and which followed the bias. Different failures "
        "with different fixes."
    ),
)
def journal_review(
    ctx: typer.Context,
    days: Annotated[
        int,
        typer.Option(
            "--days",
            "-d",
            help="Window to review, in days back from today.",
            min=1,
        ),
    ] = 7,
    pair: Annotated[
        list[str] | None,
        typer.Option("--pair", "-p", help="Restrict to these pairs, repeatable."),
    ] = None,
    tag: Annotated[
        list[str] | None,
        typer.Option("--tag", "-t", help="Restrict to these tags, repeatable."),
    ] = None,
    open_only: Annotated[
        bool,
        typer.Option(
            "--open-only",
            help="Show only trades with no exit recorded.",
        ),
    ] = False,
    output_format: Annotated[
        OutputFormat,
        typer.Option("--format", help="Rendering: table, json or csv."),
    ] = OutputFormat.TABLE,
) -> None:
    """Summarise journalled trades against the plan and the engine.

    The evening routine step. It reports the plain performance numbers, then the
    two splits that actually change behaviour: trades that followed the plan
    against trades that did not, and trades aligned with the engine's bias
    against trades taken against it. A losing week where every trade followed
    the plan and the bias is a model problem. A winning week full of trades that
    broke the plan is a discipline problem waiting to become a loss.

    Args:
        ctx: Typer context carrying the effective config.
        days: Window in days back from today.
        pair: Restrict to these pairs.
        tag: Restrict to these tags.
        open_only: Show only trades still open.
        output_format: table, json or csv.

    Every statistic comes from `fbe.journal`: `summarise`, `evaluate`,
    `evaluate_by_plan`, `evaluate_by_bias_agreement` and `discipline_flags`.
    This command selects the records and formats what it is handed, and
    computes nothing, ruled on #265. Selection is the window, through
    `fbe.journal.load`'s ``since``, then the pair, tag and open-only filters.

    Raises:
        typer.Exit: With `EXIT_UNUSABLE` when the journal exists and cannot be
            read. An empty or absent journal is not an error: it is the normal
            state of a fresh clone, and it is printed as such.

    """
    config = _effective_config(ctx)
    path = _journal_path(config)
    today = _now().date()
    since = today - timedelta(days=days)
    try:
        everything = journal_module.load(path=path)
        windowed = journal_module.load(since=since, path=path)
    except (OSError, ValueError) as error:
        typer.echo(f"The journal at {path} could not be read: {error}", err=True)
        raise typer.Exit(EXIT_UNUSABLE) from error
    pairs = {code.upper() for code in pair or ()}
    tags = set(tag or ())
    selected = [
        record
        for record in windowed
        if (not pairs or record.pair in pairs)
        and (not tags or tags & set(record.tags))
        and (not open_only or record.closed_at is None)
    ]
    review = _Review(
        days=days,
        today=today,
        path=path,
        journal_empty=not everything,
        records=selected,
        summary=journal_module.summarise(selected),
        by_conviction=journal_module.evaluate(selected),
        by_plan=journal_module.evaluate_by_plan(selected),
        by_bias=journal_module.evaluate_by_bias_agreement(selected),
        flags=journal_module.discipline_flags(selected, config.risk),
    )
    if output_format is OutputFormat.JSON:
        typer.echo(_review_json(review))
    elif output_format is OutputFormat.CSV:
        typer.echo(_review_csv(review), nl=False)
    else:
        typer.echo(_review_table(review))


@dataclass(frozen=True, slots=True)
class _Review:
    """What `journal_review` selected and what `fbe.journal` computed from it.

    Attributes:
        days: The window, in days back from ``today``.
        today: The run's date, UTC.
        path: The journal file read.
        journal_empty: Whether the journal holds no trade at all, as opposed
            to none in the window. The two print differently.
        records: The selected records.
        summary: `fbe.journal.summarise` over them, ``None`` with none closed.
        by_conviction: `fbe.journal.evaluate`.
        by_plan: `fbe.journal.evaluate_by_plan`.
        by_bias: `fbe.journal.evaluate_by_bias_agreement`.
        flags: `fbe.journal.discipline_flags`.

    """

    days: int
    today: date
    path: Path
    journal_empty: bool
    records: Sequence[TradeRecord]
    summary: journal_module.ConvictionStats | None
    by_conviction: Mapping[Conviction, journal_module.ConvictionStats]
    by_plan: Mapping[bool, journal_module.ConvictionStats]
    by_bias: Mapping[bool, journal_module.ConvictionStats]
    flags: Sequence[journal_module.DisciplineFlag]

    @property
    def open_records(self) -> list[TradeRecord]:
        return [record for record in self.records if record.closed_at is None]


REVIEW_SPLITS: tuple[tuple[str, str, bool, str], ...] = (
    ("plan", "followed", True, "Followed the plan"),
    ("plan", "broke", False, "Broke the plan"),
    ("bias", "with", True, "With engine bias"),
    ("bias", "against", False, "Against the bias"),
)
"""The two splits, in print order: (group, key, value, label). One table so the
table, JSON and CSV name the same rows."""


def _review_trades(count: int) -> str:
    """``1 trade`` or ``n trades``."""
    return f"{count} trade{'' if count == 1 else 's'}"


def _review_price(pair: str, price: float) -> str:
    """Format a price to the pair's pip, so 1.0850 does not print as 1.085."""
    return f"{price:.{round(-math.log10(pip_size(pair)))}f}"


def _review_zar(stats: journal_module.ConvictionStats) -> str:
    """Format the bucket's money in the account currency, or say it is unknown."""
    return "ZAR unknown" if stats.total_zar is None else f"ZAR {stats.total_zar:+.2f}"


def _review_marker(stats: journal_module.ConvictionStats) -> str:
    """Mark a bucket under the evidence threshold, on its own row."""
    return "  record" if stats.below_evidence_threshold else ""


def _review_split(
    review: _Review, group: str, value: bool
) -> journal_module.ConvictionStats | None:
    return (review.by_plan if group == "plan" else review.by_bias).get(value)


def _review_table(review: _Review) -> str:
    """Render the review for a terminal.

    Args:
        review: What was selected and computed.

    Returns:
        The plain numbers, the two splits, the conviction bands, the evidence
        caveat when any bucket is thin, the open trades and the discipline
        flags. Every row carries its trade count, and a thin one says
        ``record``. An empty journal or window is one sentence, never zeros.

    """
    if review.journal_empty:
        return f"The journal at {review.path} holds no trades yet."
    if not review.records:
        return (
            f"No trades opened in the {review.days} days to {review.today.isoformat()}."
        )
    closed = len(review.records) - len(review.open_records)
    lines = [
        f"{review.days} days to {review.today.isoformat()}: "
        f"{_review_trades(len(review.records))}, {closed} closed, "
        f"{len(review.open_records)} open",
    ]
    if review.summary is not None:
        whole = review.summary
        lines += [
            "",
            f"Closed P&L  {_review_zar(whole)}   Win rate "
            f"{whole.hit_rate:.0%} ({whole.hit_rate_low:.0%} to "
            f"{whole.hit_rate_high:.0%})   Average {whole.expectancy_r:+.2f}R   "
            f"{_review_trades(whole.trades)}{_review_marker(whole)}",
            "R-multiples are measured against realised risk, after lot rounding.",
            "",
        ]
        for group, _, value, label in REVIEW_SPLITS:
            stats = _review_split(review, group, value)
            if stats is None:
                continue
            lines.append(
                f"{label:<20}{_review_trades(stats.trades):<11}"
                f"{_review_zar(stats):<14}avg {stats.expectancy_r:+.2f}R"
                f"{_review_marker(stats)}"
            )
        lines += ["", "By conviction"]
        for band in reversed(Conviction):
            stats = review.by_conviction.get(band)
            if stats is None:
                continue
            win = (
                f"win {stats.hit_rate:.0%} ({stats.hit_rate_low:.0%} to "
                f"{stats.hit_rate_high:.0%})"
            )
            lines.append(
                f"{band.value:<8}{_review_trades(stats.trades):<11}{win:<25}"
                f"avg {stats.expectancy_r:+.2f}R{_review_marker(stats)}"
            )
        if whole.below_evidence_threshold:
            lines += [
                "",
                f"Every row marked record rests on fewer than "
                f"{journal_module.EVIDENCE_THRESHOLD_TRADES} closed trades: a "
                "record of what happened, not evidence about what will.",
            ]
    if review.open_records:
        lines.append("")
        lines += [
            f"Open: {record.pair} {record.direction.value} from "
            f"{_review_price(record.pair, record.entry)}, stop "
            f"{_review_price(record.pair, record.stop)}, opened "
            f"{record.opened_at.date().isoformat()}."
            for record in review.open_records
        ]
    if review.flags:
        lines += ["", "Discipline flags"]
        lines += [f"- {flag.kind}: {flag.detail}" for flag in review.flags]
    return "\n".join(lines)


def _review_json(review: _Review) -> str:
    """Render the review as JSON carrying the table's numbers.

    Args:
        review: What was selected and computed.

    Returns:
        The window, the counts, each bucket as its `ConvictionStats` fields,
        the open trades and the flags. ``summary`` is ``null`` when nothing in
        the window is closed.

    """
    closed = len(review.records) - len(review.open_records)
    payload: dict[str, object] = {
        "window": {"days": review.days, "to": review.today.isoformat()},
        "journal": str(review.path),
        "trades": len(review.records),
        "closed": closed,
        "open": len(review.open_records),
        "summary": None if review.summary is None else asdict(review.summary),
        "by_plan": {},
        "by_bias": {},
        "by_conviction": {
            band.value: asdict(stats) for band, stats in review.by_conviction.items()
        },
        "open_trades": [
            {
                "trade_id": record.trade_id,
                "pair": record.pair,
                "direction": record.direction.value,
                "entry": record.entry,
                "stop": record.stop,
                "opened_at": record.opened_at.isoformat(),
            }
            for record in review.open_records
        ],
        "flags": [
            {
                "kind": flag.kind,
                "trade_id": flag.trade_id,
                "occurred_at": flag.occurred_at.isoformat(),
                "detail": flag.detail,
            }
            for flag in review.flags
        ],
    }
    for group, key, value, _ in REVIEW_SPLITS:
        stats = _review_split(review, group, value)
        if stats is not None:
            target = payload["by_plan" if group == "plan" else "by_bias"]
            assert isinstance(target, dict)
            target[key] = asdict(stats)
    return json.dumps(payload, indent=2)


REVIEW_CSV_FIELDS: tuple[str, ...] = (
    "trades",
    "wins",
    "hit_rate",
    "hit_rate_low",
    "hit_rate_high",
    "below_evidence_threshold",
    "expectancy_r",
    "avg_win_r",
    "avg_loss_r",
    "total_r",
    "max_drawdown_r",
    "total_zar",
)
"""The `ConvictionStats` fields the CSV carries, in column order."""


def _review_csv(review: _Review) -> str:
    """Render the review's buckets as CSV, one row per bucket.

    Args:
        review: What was selected and computed.

    Returns:
        A header, then ``summary/all``, the four split rows and one row per
        conviction band present, each with the table's figures. An empty value
        is an unknown one, never zero.

    """
    rows: list[tuple[str, str, journal_module.ConvictionStats]] = []
    if review.summary is not None:
        rows.append(("summary", "all", review.summary))
    for group, key, value, _ in REVIEW_SPLITS:
        stats = _review_split(review, group, value)
        if stats is not None:
            rows.append((group, key, stats))
    for band in reversed(Conviction):
        stats = review.by_conviction.get(band)
        if stats is not None:
            rows.append(("conviction", band.value, stats))
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(("group", "key", *REVIEW_CSV_FIELDS))
    for group, key, stats in rows:
        fields = asdict(stats)
        writer.writerow(
            (
                group,
                key,
                *(
                    "" if fields[name] is None else fields[name]
                    for name in REVIEW_CSV_FIELDS
                ),
            )
        )
    return buffer.getvalue()


EVIDENCE_CAVEAT = (
    "Every figure below {threshold} independent windows is a record of what "
    "happened, not evidence about what will. A window is a report at least the "
    "horizon after the last one counted, because one morning's 28 pairs share "
    "eight currencies and reports a day apart share most of their prices. On a "
    "record that started this month that is most of them."
)
"""Sentence printed above the tables whenever any bucket is thin.

Criterion 6 of issue #286 asks for this in words rather than leaving the reader
to notice a count. It is a statement about the record's age, so it reads as the
normal case rather than as an alarm: on this account it will be true of every
figure for months. It names windows rather than rows because the row count is
printed beside it and is the larger number: a reader comparing the two against
the threshold would otherwise conclude the record is evidence on its second
morning.
"""

NO_SEPARATION = (
    "No group separates from chance on this record: every interval includes "
    "50%, or the group holds too few independent windows to say. That is a "
    "result, "
    "not a missing answer."
)
"""What the command prints when nothing in the record beat a coin.

The output has to be able to say this plainly, which is criterion 5 of issue
#286 and the reason the evaluation exists. An analysis with no way to return it
is not an analysis.
"""


def _rate_sessions(rows: Sequence[ForwardRow]) -> tuple[date, ...]:
    """Every session the joined rows priced, in order.

    Args:
        rows: Joined rows.

    Returns:
        The distinct opened and closed dates, sorted. Used only to report what
        the join covered; the join itself was given the rates.

    """
    sessions = {row.opened_at for row in rows} | {row.closed_at for row in rows}
    return tuple(sorted(sessions))


def _forward_rates(
    config: Config, first: date, last: date
) -> dict[date, dict[str, float]]:
    """Read daily spot fixings for the window the reports span.

    Args:
        config: The effective config, for the data settings the source reads.
        first: Earliest session wanted, inclusive.
        last: Latest session wanted, inclusive.

    Returns:
        ``{session: {pair: rate}}`` over `fbe.universe.MAJORS`, quoted in market
        convention, base per quote, with a session absent when the market
        published no fixing for it. Seven dollar pairs are enough for all 28,
        because `fbe.risk.convert_rate` pivots the crosses through the dollar,
        and asking for the crosses directly would invent rates the feed does
        not publish.

        A pair with no fixing on a session is left out rather than carried
        forward from the day before. A stale rate reported as that day's is a
        move measured against a price that did not exist.

        The window is clipped at today. A report younger than the horizon has
        a far edge that has not happened yet, and asking for it would ask the
        feed for sessions that do not exist; `fbe.evaluation.join_report`
        names that report as unmeasurable instead.

    Each series is asked for once over the whole window, not once per day.
    Asking day by day sends a request for every weekend and holiday, and each
    of those is its own cache key, so an offline run misses on nearly all of
    them and an online one spends the throttle on days the market was shut.

    The run is online unless the operator asked for offline, through
    ``--offline`` or `fbe.config.DataConfig.offline`. Forcing it offline here
    would make a fresh machine's first evaluation fail on a cold cache.

    Raises:
        fbe.datasources.base.SourceError: From the price source, when a series
            cannot be read: no credential, an exhausted retry, or a cold cache
            on an offline run. A failed read and a market holiday are
            different facts and only the second is an absence.

    """
    end = min(last, date.today())
    table: dict[date, dict[str, float]] = {}
    if end < first:
        return table
    source = PricesSource(config.data)
    try:
        for pair in MAJORS:
            for session, rate in source.spot_history(pair, first, end):
                table.setdefault(session, {})[pair] = rate
    finally:
        source.close()
    return dict(sorted(table.items()))


def _group_payload(stats: GroupStats) -> dict[str, object]:
    """One bucket as plain data, the same figures the table prints."""
    return {
        "label": stats.label,
        "observations": stats.observations,
        "hits": stats.hits,
        "hit_rate": round(stats.hit_rate, 4),
        "hit_rate_low": round(stats.hit_rate_low, 4),
        "hit_rate_high": round(stats.hit_rate_high, 4),
        "independent_windows": stats.windows,
        "below_evidence_threshold": stats.below_evidence_threshold,
        "avg_move": round(stats.avg_move, 6),
    }


def _evaluation_payload(result: Evaluation) -> dict[str, object]:
    """Return the whole evaluation as plain data.

    The groups are carried under the name of their grouping rather than merged
    into one list, because a reader asking "did conviction separate anything"
    is asking about one of them and a flat list would make them reconstruct it.
    """
    return {
        "rows": result.rows,
        "called": result.called,
        "independent_windows": result.windows,
        "config_digests": list(result.digests),
        "mixed_digests": result.mixed_digests,
        "separating": list(result.separating),
        "shows_no_separation": result.shows_no_separation,
        "by_conviction": [_group_payload(entry) for entry in result.by_conviction],
        "by_direction": [_group_payload(entry) for entry in result.by_direction],
        "by_agreement": [_group_payload(entry) for entry in result.by_agreement],
        "by_alignment": [_group_payload(entry) for entry in result.by_alignment],
    }


def _evaluation_csv(result: Evaluation) -> str:
    """Return the same figures as rows, one per bucket, with its grouping named."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(
        (
            "grouping",
            "label",
            "observations",
            "hits",
            "hit_rate",
            "hit_rate_low",
            "hit_rate_high",
            "independent_windows",
            "below_evidence_threshold",
            "avg_move",
        )
    )
    for grouping, entries in (
        ("conviction", result.by_conviction),
        ("direction", result.by_direction),
        ("agreement", result.by_agreement),
        ("alignment", result.by_alignment),
    ):
        for entry in entries:
            writer.writerow(
                (
                    grouping,
                    entry.label,
                    entry.observations,
                    entry.hits,
                    f"{entry.hit_rate:.4f}",
                    f"{entry.hit_rate_low:.4f}",
                    f"{entry.hit_rate_high:.4f}",
                    "" if entry.windows is None else entry.windows,
                    str(entry.below_evidence_threshold).lower(),
                    f"{entry.avg_move:.6f}",
                )
            )
    return buffer.getvalue().rstrip("\n")


def _evaluation_table(result: Evaluation) -> str:
    """Render the evaluation for a terminal.

    The interval is printed beside every rate rather than instead of it, and a
    thin bucket is marked in the row as well as in the sentence above the
    tables: a reader scanning one line should not have to remember a caveat
    from twenty lines up.
    """
    lines: list[str] = [
        f"Forward record: {result.rows} rows, {result.called} carrying a call, "
        f"from {result.windows} independent windows.",
    ]
    if result.mixed_digests:
        lines.append(
            "Pooled across "
            f"{len(result.digests)} config digests ({', '.join(result.digests)}). "
            "Cross-sectional scores depend on the weights that made them, so "
            "these figures mix runs that are not strictly comparable."
        )
    if any(
        entry.below_evidence_threshold
        for entry in (
            *result.by_conviction,
            *result.by_direction,
            *result.by_agreement,
            *result.by_alignment,
        )
    ):
        lines.append(EVIDENCE_CAVEAT.format(threshold=EVIDENCE_THRESHOLD_TRADES))
    lines.append("")

    for title, entries in (
        ("By conviction", result.by_conviction),
        ("By direction", result.by_direction),
        ("By pillar agreement", result.by_agreement),
        ("Journal, by alignment with the bias", result.by_alignment),
    ):
        if not entries:
            continue
        lines.append(title)
        lines.append(
            f"  {'group':<36}{'win':>5}{'n':>5}{'hit':>8}{'95% interval':>18}"
            f"{'avg move':>12}"
        )
        for entry in entries:
            interval = f"{entry.hit_rate_low:6.1%} to {entry.hit_rate_high:6.1%}"
            mark = "  record only" if entry.below_evidence_threshold else ""
            windows = "-" if entry.windows is None else str(entry.windows)
            lines.append(
                f"  {entry.label:<36}{windows:>5}{entry.observations:>5}"
                f"{entry.hit_rate:>8.1%}{interval:>18}{entry.avg_move:>12.3%}{mark}"
            )
        lines.append("")

    if result.shows_no_separation:
        lines.append(NO_SEPARATION)
    else:
        lines.append(
            "Above chance, with enough independent windows to say: "
            + ", ".join(result.separating)
            + ". That is what this record shows, over these rows, under these "
            "weights. It is not a forecast."
        )
    return "\n".join(lines)


@app.command(
    help=(
        "Report what the forward bias record and the journal say: hit rate "
        "and average move by conviction, direction and pillar agreement, each "
        "with its interval and its sample."
    ),
)
def evaluate(
    ctx: typer.Context,
    reports_dir: Annotated[
        Path | None,
        typer.Option(
            "--reports",
            help=(
                "Directory of dated report sidecars. Defaults to the "
                "configured reports directory."
            ),
        ),
    ] = None,
    journal_path: Annotated[
        Path | None,
        typer.Option(
            "--journal",
            help=(
                "Journal file to split by alignment with the bias. Defaults "
                "to trades.jsonl in data.journal_dir, which a fresh clone "
                "does not have."
            ),
        ),
    ] = None,
    output_format: Annotated[
        OutputFormat,
        typer.Option(
            "--format",
            help="Rendering: table for reading, json or csv for piping.",
        ),
    ] = OutputFormat.TABLE,
) -> None:
    """Report whether the recorded bias preceded the move, and whether it did not.

    This is the only command that can answer the question the project exists to
    ask, and the only one whose useful answer may be "nothing here". Phase 1
    settled correctness and Phase 3 settled coherence; neither establishes that
    the model predicts anything.

    Every rate carries the number of observations behind it and a Wilson
    interval around it, and a group under `fbe.journal.EVIDENCE_THRESHOLD_TRADES`
    independent as-of windows is marked as a record rather than evidence, in the
    row and in a sentence above the tables. Windows rather than rows, because
    one report's 28 rows are one view of eight currencies, and reports closer
    together than the horizon share most of their prices; see
    `fbe.evaluation.independent_windows`.

    The pairs the engine put at ``NONE`` are reported as their own group: they
    are the control, and if they perform like the backed ones then the
    conviction ladder separated nothing.

    Args:
        ctx: Typer context carrying the effective config.
        reports_dir: Where the dated sidecars live.
        journal_path: The journal to read for the alignment split.
        output_format: table, json or csv. All three carry the same figures.

    Raises:
        typer.Exit: With `EXIT_UNUSABLE` when the reports directory holds no
            readable report, when the forward prices could not be read, or
            when no report's window could be priced. An
            empty evaluation printed as zeros would read as a model that called
            nothing right, which is a different fact from a record that cannot
            be measured yet.

    Nothing printed is a claim about what the model will do. The figures are
    counts over what it did, and the interval beside each one is how wide the
    record leaves the answer.

    """
    config = _effective_config(ctx)
    directory = reports_dir if reports_dir is not None else config.data.reports_dir
    if not directory.is_dir():
        typer.echo(
            f"No reports directory at {directory}, so there is no forward "
            "record to evaluate. Run fbe report each morning to build one.",
            err=True,
        )
        raise typer.Exit(EXIT_UNUSABLE)

    # Read only for the window's edges, so a sidecar that will not decode is
    # skipped here and named by `join_reports` below rather than raising out of
    # the command. A day that drops is the day something went wrong, and it has
    # to reach the reader as a line rather than as a traceback.
    asofs: list[date] = []
    for sidecar in sorted(directory.glob(report_module.SIDECAR_GLOB)):
        try:
            asofs.append(report_module.load_report(sidecar).asof)
        except (OSError, ValueError):
            continue
    asofs.sort()
    if not asofs:
        typer.echo(
            f"No reports in {directory}, so there is no forward record to "
            "evaluate. Run fbe report each morning to build one.",
            err=True,
        )
        raise typer.Exit(EXIT_UNUSABLE)

    try:
        rates = _forward_rates(
            config,
            asofs[0] + timedelta(days=1),
            asofs[-1] + timedelta(days=config.scoring.horizon_days),
        )
    except SourceError as error:
        # A failed read is not an empty window. Reported as one, the command
        # would go on to say the reports are younger than the horizon, which
        # sends the operator after the wrong cause.
        typer.echo(
            f"Could not read the forward prices, so nothing can be evaluated: {error}",
            err=True,
        )
        raise typer.Exit(EXIT_UNUSABLE) from error
    joined = join_reports(directory, rates, scoring=config.scoring)
    if not joined.rows:
        for problem in joined.problems:
            typer.echo(problem, err=True)
        typer.echo(
            "No report's window could be priced, so there is nothing to "
            "evaluate yet. The reasons are above; the usual one is that the "
            "newest reports are younger than the horizon.",
            err=True,
        )
        raise typer.Exit(EXIT_UNUSABLE)

    path = journal_path if journal_path is not None else _journal_path(config)
    result = evaluate_record(joined.rows, load(path=path), scoring=config.scoring)

    if output_format is OutputFormat.JSON:
        typer.echo(json.dumps(_evaluation_payload(result), indent=2))
    elif output_format is OutputFormat.CSV:
        typer.echo(_evaluation_csv(result))
    else:
        typer.echo(_evaluation_table(result))

    for problem in joined.problems:
        # To stderr, so a redirected json or csv stays machine readable. A gap
        # that is not reported flatters every figure computed from what remains.
        typer.echo(problem, err=True)
