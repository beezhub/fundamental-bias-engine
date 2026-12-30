# Interfaces: the CLI, the report and the dashboard

Two surfaces sit on top of the engine. The `fbe` command line is the working
surface, used at the desk. The HTML dashboard is the read-only surface, built
once in the morning and opened on a phone during the session. Both render the
same `BiasReport`, so they cannot disagree.

Everything here is the directional bias layer only. Entries and exits stay with
the trendline and channel rules on the 1h and 4h charts.

## Design rules

**One command per step of the routine.** The trading plan already fixes a daily
routine. The command surface follows it rather than inventing a new one, so
there is never a question of which command belongs to which part of the day.

**Fetching is separate from scoring.** `refresh` is the only command that can be
slow or fail on the network. Everything downstream reads the cache, which means
scoring is instant, repeatable, and still works when the connection is bad. A
failed fetch at 07:00 leaves yesterday's cache intact and scoreable rather than
leaving the morning with nothing.

**Every run is reproducible.** A run is pinned by two things: `--asof`, which
excludes observations released after that date, and the config digest, which
pins the weights. Both appear on every report.

**Exit codes are part of the contract**, so commands can be chained in a shell
script without parsing output:

| Code | Meaning |
|---:|---|
| 0 | The command did what it was asked. `size` on unknown calendar coverage is here, with the reason printed on the ticket. |
| 1 | It ran, but the result should not be traded on: every source failed, coverage collapsed, `doctor --strict` found a warning, the smallest size the broker accepts breaks the risk cap, or `size` had no engine view, conviction or rate to work from. |
| 2 | Usage error, raised by the argument parser. |
| 3 | A guard rule refused: `size` inside a blackout window without `--force`, a portfolio limit breached, or unknown calendar coverage over a central bank rate decision once there is a rate-decision calendar to check. Not an error, a decision. |

**Unknown calendar coverage does not exit 3 today.** The owner's ruling on #24
splits the fail direction by event category: fail closed for a rate decision,
fail open with the marker visible for a statistical release. The fail-closed
half needs the scheduled-meeting calendars that reach past the weekly feed's
horizon, and those do not exist, so nothing can decide whether a gap in
coverage is hiding a rate decision. `size` therefore prints which of the three
coverage reasons applies and when the coverage ends, and exits 0. That is the
warning path, not a refusal: the answer is usable and it carries a caveat the
reader has to act on themselves. A rate decision the feed does show inside the
fetched week is a plain `event` blocker and already blocks the pair.

Exit 1 would be wrong for either half. It means the command ran and the result
should not be traded on, and neither an entitled refusal nor a usable answer
with a caveat is that. `docs/risk-and-execution.md` section 5 carries the policy
and the interim rule.

## Global options

| Option | Default | Meaning |
|---|---|---|
| `--config`, `-c` | `config.yaml` at the repo root if present | Config file for this run. |
| `--offline` | off, so the file or the defaults decide | Read the cache only, never touch the network. One-way: passing it forces offline on, omitting it changes nothing. There is no `--online`, because the flag exists to make a run reproducible and a flag that can undo it is a flag that will. |
| `--verbose`, `-v` | off | Repeatable. Once shows per-source timings, twice shows every request and every pillar input. |

The global callback only captures these flags. The config itself is resolved
lazily, so `fbe <command> --help` still works when the config file is broken.
A tool you cannot ask for help is a poor tool to debug with.

One invocation resolves one config, cached on the Typer context, so two
commands in the same run cannot produce two digests.

### Where a setting comes from

Three layers, each overriding the one before it, field by field:

1. The built-in defaults in `fbe.config`.
2. `config.yaml`, or the file given to `--config`. Top-level keys are the
   section names `risk`, `scoring` and `data`, each holding that section's
   field names.
3. `FBE_<SECTION>_<FIELD>` environment variables, upper-cased, such as
   `FBE_DATA_OFFLINE` or `FBE_SCORING_MIN_SPREAD_LOW`. `FRED_API_KEY` keeps
   its own name, because that is the name the vendor documents.

A key in the file that names no field, and a variable carrying the `FBE_`
prefix that names no field, both raise and name the offending setting. A
setting that silently does nothing is a setting the operator believes is
applied. `scoring.weights` is the one field that must be given in full: a
block naming some pillars would be merged over the defaults and leave a total
nobody chose.

Loading is not judging. A config that `Config.validate` would reject still
loads, so `fbe doctor` can print the problem rather than the resolver hiding
it behind an exception.

Once resolved, the config is validated before it is used. Every command that
scores or sizes from the config (`score`, `bias`, `report` and `size`) calls
`Config.validate` first through `cli._require_valid_config`, and refuses to run
on a non-empty result, printing each problem on its own line to stderr and
exiting 1. `dashboard` is not in that list: it neither scores nor sizes, it
renders a run that was already scored. `validate` rejects weights that do not
cover every pillar, are negative or do not sum to 1.0, a risk cap above the
plan's 2%, and any threshold ordering that would leave a scoring formula
undefined or a conviction band empty. A config that fails here would not crash
the engine. It would produce a report that looks normal and is wrong, which is
why the refusal happens before any number is computed, and why `report` refuses
before it writes rather than after: the file is the committed audit trail and
re-running the date does not recover the correct call.

`fbe doctor` calls `validate` too and does not refuse. It reports every problem
as its first check and carries on with the rest, because reporting is what it is
for and a `doctor` that stopped on a bad config would hide the other checks the
operator ran it to see. Its exit codes are unchanged: 1 on a failing check, 0 on
a warning without `--strict`.

The refusal goes to stderr rather than stdout so that `fbe score --format csv >
monday.csv` puts it in front of the operator instead of into the file, where a
parser would meet prose in place of rows.

## The daily sequence

| Routine step (trading plan) | Command |
|---|---|
| 1. Morning: news and economic calendar review | `fbe refresh` then `fbe calendar --hours 24` |
| 2. Pre-market analysis | `fbe score --pillars`, `fbe bias --majors --min-conviction medium --tradeable-only` |
| 2. Pre-market, durable record | `fbe report`, `fbe dashboard` |
| 3. Trading session, at the moment of entry | `fbe calendar --pair EURUSD --hours 4`, `fbe size EURUSD --entry ... --stop ...` |
| 4. Trade management, position open | `fbe calendar --hours 6` |
| 5. Post-market review, 7. evening journal | `fbe journal import <export>`, `fbe journal add ...`, `fbe journal review --days 7` |
| Anything looks wrong, any time | `fbe doctor` |

A whole morning is four commands:

```console
$ fbe refresh && fbe calendar --hours 24 && fbe report && fbe dashboard
```

`doctor` sits outside the routine on purpose. When the output looks wrong the
temptation is to blame the model. `doctor` checks the four cheaper explanations
first: bad config, missing key, stale cache, dead source.

## Command reference

Every console block below is illustrative. The numbers show the shape and
wording of the output, not measured results: nothing in this project has been
validated against out-of-sample returns yet.

### `fbe doctor`

Checks, in order: `Config.validate` problems such as pillar weights that do not
sum to 1.0 or a risk cap above the plan's 2%; the broker profile's confirmation
state and its `min_lot`, `lot_step` and `contract_size`, an unconfirmed profile
warning so `--strict` exits 1 on it; presence of each credential;
cache writability, entry count and age against `cache_ttl_hours`;
`DataSource.available` plus a live probe for every source unless `--offline`;
whether a previous report exists to diff against; and what the trade journal
holds. Each check prints its own verdict, so one failure does not hide the rest.

The reports check compares the config digest of the newest report, chosen by
the as-of date in its name rather than by sorting names, so neither
`bias-20260101.json` nor `bias-backup.json` is mistaken for the newest (#293). A
name with no date is never compared. Every other report is checked from its
first and last bytes only, which must be `{` and `}`: reports run to tens of
megabytes, and the damage they suffer is a write cut short. Each damaged one is
named on its own warning line, because that morning will be missing from the
evaluation while the record line still counts it present. A file corrupted in
the middle with both ends intact is not caught.

The reports check prints a second line for the forward record: the weekdays
between the earliest report on disk and today that have no report, counted, or
`forward record unbroken` with the span it covers. Presence is read from the
filename alone, so a report that exists but cannot be decoded still counts as
that morning rather than as a missing one. A damaged older one is named on its
own line, as above. Weekends are not gaps; public holidays are, because the engine
carries no holiday calendar. Today is never reported as missing, since `doctor`
runs before the morning's report as often as after it. A long gap prints a
count and the first eight days rather than one line each. An empty reports
directory, which is what a fresh clone has, checks nothing. A gap is a warning,
so the run still exits 0 unless `--strict` is set.

The reason it is a check at all: Phase 6 needs at least six months of biases
recorded before the outcome was known, and a bias cannot be recorded after the
fact. A gap noticed in month six is a hole in the record for good, so the
cheapest time to see it is the morning it happens.

Two kinds of file stop the record check rather than being skipped or counted,
and both are named. A name carrying no date could be any morning, so the days
around it cannot honestly be called missing. A name dated after today is a file
that should not exist yet, and reporting the record around it would assert an
unbroken span over days nothing examined. Both listings are bounded the same
way the gap list is.

The journal line states facts about `trades.jsonl` in `data.journal_dir`: the
resolved path, so a wrong setting is visible, the number of distinct trades, so
a count lower than the trades you know you took can be noticed, and the date the
newest one opened. A trade journalled at entry and again at exit counts once.
The status follows what was read: `ok` for a readable file, `warn` when there is
no file, and `fail` when a line cannot be parsed, quoting why. A fresh install
has no journal, so `--strict` exits 1 on that warning until the first trade is
recorded, as it does for an unconfirmed broker. Every journal line ends with
`not a backup check`. The engine can see the file and cannot see whether a copy
of it exists anywhere else, and the journal is git-ignored, so backing it up is
yours.

The probe is a request the source vouches for, not a bare GET of its root. A
source that describes one (`BaseDataSource.probe_request`) is asked that, and a
2xx whose body the source does not recognise as its own content is a warning,
`stooq answered but did not serve its own content: ...`, with no latency. That
is the line Stooq's anti-bot page produces: it arrives as HTTP 200 with HTML,
and a status check alone printed it as `stooq 310ms`. A source that describes
no probe request is judged on the status of its root, as before, because doctor
cannot tell what that source's content looks like and refusing a healthy root
that serves no data would be the same defect with the sign flipped. The
warning is distinct from a timeout, from a credential refusal (HTTP 401 or
403) and from an error status, since each needs a different response from the
operator.

| Option | Default | Meaning |
|---|---|---|
| `--timeout` | `5.0` | Seconds per reachability probe. |
| `--strict` | off | Exit 1 on warnings, not only on hard failures. |
| `--show-keys` | off | Print the first four characters of each key. Off by default so output can be pasted anywhere. |

```console
$ fbe doctor
config          ok        weights sum to 1.000, risk cap 2.0%
broker          warn      generic-retail-micro unconfirmed: min_lot 0.01, lot_step 0.01, contract_size 100000; confirm against the broker contract and place one minimum-size trade (docs/risk-and-execution.md section 7)
credentials     ok        FRED_API_KEY present
cache           warn      37 entries, oldest 19h (ttl 12h): run fbe refresh
sources         ok        fred 240ms, stooq 310ms, cftc 890ms
                warn      forexfactory unreachable (timeout after 5.0s)
reports         ok        last report 2026-09-08, config digest matches
                warn      4 weekdays missing from the forward record: 2026-09-09, 2026-09-10, 2026-09-11, 2026-09-14
journal         ok        data/journal/trades.jsonl: 3 trades, newest opened 2026-09-11; not a backup check
4 warnings.
```

### `fbe refresh`

| Option | Default | Meaning |
|---|---|---|
| `--source`, `-s` | all available | Repeatable subset, for example `-s fred -s cftc`. A name no source answers to is a usage error, not a silently narrower run. |
| `--force`, `-f` | off | Drop the selected sources' cached responses, so a request inside the TTL goes back to the provider. Use after a data correction or a source outage. Refused with `--offline`, which could empty the cache and refill none of it. |
| `--since` | scoring lookback | Earliest period to request, `YYYY-MM-DD`. Defaults to `scoring.lookback_years` before today. |

Each `(indicator, currency)` is requested from the one source its `SeriesRef`
names and from no other. `manual` is the exception: it is asked for the whole
request and runs last, so an operator's entry overrides a fetched value for the
same indicator, currency and period. That is what makes a known-bad vendor print
correctable without editing the registry.

A source that fails is a named gap rather than the end of the run: the other
sources still complete, and the failure is printed against the source that
raised it. A source that is not configured, or whose code has not landed yet,
is printed as skipped with the reason, because a source missing from the output
and a source that returned nothing are different facts.

A source that is asked one series at a time, which today is `oecd`, can come
back partial: its counts line carries the word `partial` and how many series
failed, and one indented line per failed series follows, naming the currency,
the indicator and the error. The counts are what was served, so the line still
reconciles with the cache. A partial source is usable and does not change the
exit code (ADR 0015).

Such a source can also report a series it could not judge, which is a third
answer and not a failure. A window narrower than one release cycle of that
series, after its own publication lag, is empty whether the series is live or
dead, so the source says so instead of naming it dead. `--since` a few days back
is what produces it. The counts line then carries how many of the series were
not judged, and each takes its own indented line, worded `not judged` rather
than `failed` and carrying the window, the lag and the cycle. The status is
unaffected: a source that lost nothing is still completed, with the observations
it served, which for a window this narrow can be none.

The closing block lists every indicator the run holds no usable observation
for, built by `fbe.datasources.collect.observed_gaps`. A currency is listed
when the run holds no print for it, or when its newest print is older than that
leg's staleness allowance on the run date, aged from `period` the way the
pillars age it. Only legs routed to a source that ran are judged, so
`--source fred` does not list every OECD series as missing. An indicator no
pillar reads carries `(registered, not scored)` on its line, because its gap
costs no score.

Until 2026-10-01 this block came from `registry.stale_refs`, which ages the
date a person last checked each series by hand rather than the data fetched.
A refresh that had just fetched a two-day-old yield printed it as missing for
all eight currencies.

Exit 1 means the run reconciled no observations at all, which covers both every
source failing and coverage collapsing.

```console
$ fbe refresh -s fred -s oecd -s ecb -s cftc
fred          142 series       1,284 observations     8.2s
oecd          38 series        1,921 observations     196.4s  partial (1 of 39 series failed)
  oecd        JPY policy_rate failed (SourceError: oecd could not fetch ... after 3 attempts)
ecb           failed (SourceError: ecb could not supply EUR: ... after 3 attempts)
boc           skipped (not selected)
mof_jp        skipped (not selected)
boe           skipped (not selected)
rba           skipped (not selected)
snb           skipped (not selected)
rbnz          skipped (not selected)
cftc          failed (SourceError: cftc could not fetch ... after 3 attempts)
Coverage gaps, aged at 2026-09-15:
  current_account_gdp   USD, EUR, GBP, JPY, CHF, CAD, AUD, NZD
  yield_2y_chg_1m       USD, EUR
  yield_2y_chg_3m       USD, EUR
Cache: 41 entries, newest 0m old.
```

A window too narrow to judge anything, which is the same run on 2026-09-28
asked for eight days instead of five years. The series are named in indicator
then currency order, and two of the 38 lines are picked out here:

```console
$ fbe refresh -s oecd --since 2026-09-20
oecd          0 series         0 observations         114.0s  (38 of 38 series not judged)
  ...
  oecd        AUD cpi_yoy not judged (oecd served no observation for cpi_yoy AUD (...) between 2026-09-20 and 2026-09-28; that window judges nothing, because 8 days less this leg's 120-day publication lag does not span the 92-day quarterly cycle)
  ...
  oecd        GBP cpi_yoy not judged (oecd served no observation for cpi_yoy GBP (...) between 2026-09-20 and 2026-09-28; that window judges nothing, because 8 days less this leg's 45-day publication lag does not span the 31-day monthly cycle)
  ...
```

Nothing there is a failure, and nothing is named dead. The run still exits 1,
because it reconciled no observations, which is the rule above rather than a
verdict on the source.

### `fbe score`

One row per currency, strongest to weakest, on the -3 to +3 band. Ranks always
come from the full universe even when `--currency` narrows the printed rows,
because the scores are cross-sectional: a currency has no standing except
relative to the others.

| Option | Default | Meaning |
|---|---|---|
| `--asof` | today | Point-in-time cutoff, `YYYY-MM-DD`. Later releases are excluded. |
| `--format` | `table` | `table`, `json` or `csv`. |
| `--pillars` / `--no-pillars` | off | Show the seven pillar scores behind each composite. |
| `--currency`, `-C` | all | Repeatable row filter. |
| `--audit` | off | Also print the pillar audit: what each pillar scored, every absence with which of three things happened to it, and the pillar cross-correlations. Computed over the whole universe even when `--currency` narrows the table, since every figure in it is cross-sectional. |

```console
$ fbe score --pillars
asof 2026-09-09   config 8f2c1a9d4b70

  #  CCY  Composite  Disp   Cov    Mon    Inf    Gro    Emp    Ext    Pos    Rsk
  1  USD      +1.42  0.61  100%  +1.90  +0.80  +1.10  +0.60  -0.40  +1.20  +0.90
  2  CHF      +0.77  0.44  100%  +0.30  +1.10  +0.20  +0.50  +1.40  +0.60  +1.10
  3  GBP      +0.31  1.02   86%  +1.20  +1.40  -0.60  -0.30  -1.10  +0.40  +0.20
  4  CAD      -0.05  0.55  100%  -0.20  +0.10  +0.30  -0.40  +0.20  -0.30  -0.10
  5  EUR      -0.89  0.38  100%  -1.30  -0.70  -0.90  -0.50  +0.30  -0.80  -0.20
  6  AUD      -0.94  0.71  100%  -0.80  -0.20  -1.40  +0.10  -0.90  -1.30  -1.10
  7  NZD      -1.06  0.66  100%  -1.10  -0.40  -1.20  -0.30  -0.70  -1.40  -1.00
  8  JPY      -1.18  1.31   71%  -2.10  -1.60  +0.40  +0.20  +1.10  -1.90  +0.80
```

Dispersion is the spread across pillars: JPY at 1.31 means the pillars
disagree, so cut conviction on anything with a JPY leg. Coverage below 100%
means part of the pillar weight had no usable data. Neither sentence is printed
by the command; they are here to read the table by.

The figures above are illustrative and the layout is not. `tests/test_cli_score.py`
holds the renderer to this block character for character, so a column width or a
heading that drifts from it fails. The numbers do not reconcile: a composite is
the effective-weighted mean of the pillar cells beside it, and under the weights
in `ScoringConfig` USD's row gives +1.085 rather than the +1.42 printed. Do not
build a numeric fixture on them. The worked example that does reconcile is
section 7 of `docs/scoring-spec.md`.

The pillar columns are the reason `--pillars` exists. A composite of +1.42 that
rests on one dominant pillar and a composite of +1.42 where seven pillars agree
are different trades, and the ranking alone cannot tell them apart.

### `fbe bias`

| Option | Default | Meaning |
|---|---|---|
| `--asof` | today | Point-in-time cutoff. |
| `--majors` / `--all-pairs` | all pairs | Restrict to the seven dollar majors. |
| `--min-conviction` | `none` | Drop pairs below `none`, `low`, `medium` or `high`. |
| `--tradeable-only` | off | Hide pairs carrying a blocker. |
| `--matrix` / `--ranked` | ranked | Grid layout instead of the ranked list. Table or `json`; refused with `--top` or `csv`. |
| `--top`, `-n` | all | Truncate the ranked list. |
| `--format` | `table` | `table`, `json` or `csv`. |

```console
$ fbe bias --majors --min-conviction medium --tradeable-only
asof 2026-09-09   config 8f2c1a9d4b70

Pair    Dir     Conv      Spread    Base   Quote  Agree  Notes
NZDUSD  short   medium     -2.48   -1.06   +1.42   100%  cost:unchecked, event:unchecked
AUDUSD  short   medium     -2.36   -0.94   +1.42   100%  cost:unchecked, event:unchecked
EURUSD  short   medium     -2.31   -0.89   +1.42    90%  cost:unchecked, event:unchecked

4 majors hidden by the filters:
  USDJPY  spread +2.60, conviction low, below medium
  USDCAD  spread +1.47, conviction low, below medium
  GBPUSD  spread -1.11, conviction low, below medium
  USDCHF  spread +0.65, conviction none, below medium; blocked: no_edge

No calendar was consulted: the blackout filter and the 24-hour conviction cap did not run, so no tier here is capped for an imminent release. Check the calendar by hand before acting on a row.
```

This block is a real run. It is reproduced from the renderer against the
pillar cells the `fbe score --pillars` example above publishes, so the two
console blocks are one run, and `tests/test_cli_bias.py` holds the renderer to
it line by line. The composites are still illustrative, for the reason the
score section gives: they do not reconcile with their own pillar cells under
the shipped weights. Everything the bias layer derives from them does
reconcile, which is why USDJPY is demoted to low conviction despite carrying
the widest spread in the run. JPY's coverage is 71% and its pillars disagree at
a dispersion of 1.31, and `conviction_for` demotes on each.

Every row carries `cost:unchecked`, because no execution layer supplies a
dealing cost yet. Since #335 the command reads the news calendar for today: each
pair lists its own release windows as a non-blocking `event:window`, for example
`event:window: USD CPI y/y at 2026-10-05 14:30 SAST, no entries 14:00 to 15:30
SAST`, and a calendar that could not be read gives `event:unknown` with the
reason. A release later in the day never blocks a pair or lowers its tier: there
is news on most days, and the owner's rule is to avoid entering inside the
window, which is checked at the entry moment. A run for any date other than
today reads no calendar and carries `event:unchecked`, because the feed holds
the current week only. The 24-hour conviction cap (`EventHorizonGuard`) is not
wired: it would demote most pairs most days. A row is never silent about a
check: `cost:unchecked` says the cost was not checked, and a row with no calendar
marker on a run that read the calendar has no window that day. A row with an
empty Notes column would mean every check ran and every check passed, which
cannot happen until a dealing cost is supplied.

The closing note says the same thing about the check that leaves no marker.
`build_pair_biases` caps conviction for a release inside 24 hours, and with no
guard to consult that cap does not run, so no tier in the table has been
adjusted for an imminent release. The blackout marker announces its own
absence on each row; this one has to be said once for the run.

Each hidden pair names the field that removed it. `--min-conviction` reports
the conviction the pair carries and the floor it was asked for;
`--tradeable-only` reports the blockers `fbe.bias.apply_filters` recorded, by
name, because the reader's next action differs completely between `coverage`,
which means go and look at why the data is thin, and `event`, which means wait
for the release. Only the kinds that actually block are named: two of the eight
say a check never ran, and neither is a reason a pair was dropped. A pair
removed by both filters says both, as USDCHF does.

The reason is decided once, by the same comparison that removed the row, and
carried to the renderer rather than worked out again there. Two evaluations of
one decision can disagree, and the disagreement reads as a pair listed with an
empty reason or with a clause naming a filter that did not remove it.

`--top` is not a filter. It shortens the printed list and moves no pair into
the hidden block, because a pair below the cut was not rejected by anything and
has no reason to give. It truncates the table, the JSON and the CSV together.
`--majors` is not in the hidden block either: it chooses which market to look
at, which is why the example counts four majors hidden out of seven rather than
twenty-five pairs hidden out of twenty-eight.

`--format csv` writes `blockers` as a JSON array in one field. Two of the eight
kinds carry a payload whose reason names a release and its scheduled time, so
it holds spaces and can hold a comma, and any single-character delimiter tears
the one blocker a reader most needs intact.

A run where every currency scored on nothing still prints its rows, because the
absence is what there is to see, and exits 1: coverage collapsing is what that
code means, and a zero would read as a working engine with no opinions.

The matrix view answers a different question. It is the same run as the
score table above, laid out base down the rows and quote across, and every
cell reads along its own row: a positive number means the row currency is the
fundamentally stronger of the two.

```console
$ fbe bias --matrix
asof 2026-09-09   config 8f2c1a9d4b70

base \ quote    USD    EUR    GBP    JPY    CHF    CAD    AUD    NZD
USD               .  +2.31  +1.11  +2.60  +0.65  +1.47  +2.36  +2.48
EUR           -2.31      .  -1.20  +0.29  -1.66  -0.84  +0.05  +0.17
GBP           -1.11  +1.20      .  +1.49  -0.46  +0.36  +1.25  +1.37
JPY           -2.60  -0.29  -1.49      .  -1.95  -1.13  -0.24  -0.12
CHF           -0.65  +1.66  +0.46  +1.95      .  +0.82  +1.71  +1.83
CAD           -1.47  +0.84  -0.36  +1.13  -0.82      .  +0.89  +1.01
AUD           -2.36  -0.05  -1.25  +0.24  -1.71  -0.89      .  +0.12
NZD           -2.48  -0.17  -1.37  +0.12  -1.83  -1.01  -0.12      .

No calendar was consulted: the blackout filter and the 24-hour conviction cap did not run, so no tier here is capped for an imminent release. Check the calendar by hand before acting on a row.
```

Reading down the USD column shows every other currency losing to it. That is
the moment to notice the trade is the dollar, not the pair, and to pick the leg
with the best chart rather than the widest spread.

A run holds 28 pairs in market convention and the grid has 56 populated cells,
so half of them are mirrors. `fbe.report._grid` builds them: spread negated,
legs swapped, direction inverted, conviction unchanged. Both renderers print
what they are given. That arithmetic lives in one function on purpose, because
a mirrored cell left in convention still shows a plausible number under the
wrong row header, and the error would be invisible in exactly the half of the
grid nobody double-checks.

The diagonal prints `.`: a currency has no bias against itself, and a `0.00`
there would read as the engine finding two economies level. A cell prints `-`
when the run being shown holds no row for that pair, which is what the filters
produce: `--majors`, `--min-conviction` and `--tradeable-only` narrow the pool
the grid is built from, so a pair they removed is an empty cell and is named
below the grid exactly as it is below the list. `--matrix --majors` therefore
fills the USD row and the USD column and nothing else.

`--format json` nests the grid base then quote, each cell carrying the same
fields as a ranked row, under a `"view": "matrix"` key. A mirrored cell's
`pair` is the cell's own name, `USDEUR` on USD's row, and not market
convention; it is there to be read, and must not be fed to anything that
takes a pair list. Two combinations are refused with exit code 2: `--top`,
because a grid has no top and ignoring the option would print 56 cells under
a flag that asked for fewer, and `--format csv`, because a flat file of the
grid is a pair list with 28 pairs written backwards.

### `fbe calendar`

Each event is expanded into a window using the configured minutes either side,
then overlapping and touching windows are merged, so the output is a short list
of times to stand aside rather than a wall of releases. The merge is across the
selection rather than per pair: `--currency` and `--pair` decide which releases
are in it, and the windows are that selection's shape, which is the rule
`calendar_guard.blackout_windows` documents. Times print in the local zone
with the offset shown: a calendar that is ambiguous about the hour is worse than
no calendar.

| Option | Default | Meaning |
|---|---|---|
| `--hours`, `-H` | `24` | Horizon from now. |
| `--currency`, `-C` | all | Repeatable currency filter. |
| `--pair`, `-p` | all | Repeatable, matches either leg. The check to run before pressing the button. |
| `--impact` | `high` | Minimum published impact. |
| `--blackouts` / `--events` | events | Merged windows per pair instead of the event list. |
| `--format` | `table` | `table`, `json` or `csv`. |

```console
$ fbe calendar --hours 24
Local time Wed 16 Sep 12:00 +02:00, horizon 24h to Thu 17 Sep 12:00 +02:00

When                     CCY  Impact   Release                            Blackout
Wed 16 Sep 13:00 +02:00  EUR  High     Retail Sales m/m                   12:30 - 14:00
Wed 16 Sep 15:30 +02:00  USD  High     CPI y/y                            15:00 - 17:00
Wed 16 Sep 16:00 +02:00  USD  High     Fed Chair Powell Speaks            15:00 - 17:00
Thu 17 Sep 03:30 +02:00  AUD  High     Employment Change                  03:00 - 04:30
```

The offset is on every stamp, not stated once at the top, because a reader
scanning one row acts on that row.

Two releases sharing a window is the merge working: CPI at 15:30 and the
speaker at 16:00 give 15:00-16:30 and 15:30-17:00, and reporting two windows
would invite someone to trade the half hour between them.

```console
$ fbe calendar --hours 24 --blackouts
Local time Wed 16 Sep 12:00 +02:00, horizon 24h to Thu 17 Sep 12:00 +02:00

From                     To       Releases
Wed 16 Sep 12:30 +02:00  14:00    EUR Retail Sales m/m
Wed 16 Sep 15:00 +02:00  17:00    USD CPI y/y; USD Fed Chair Powell Speaks
Thu 17 Sep 03:00 +02:00  04:30    AUD Employment Change
```

A window is reported whole whenever any part of it touches the horizon, and it
is never trimmed to fit, because what a trader needs from a window is when it
ends. A release outside the horizon that holds a window open is still named on
its row: a window with no visible cause reads as a rendering fault.

Coverage that does not reach the end of the horizon says how far it does reach
and exits 0. The feed publishes one week at a time, so a Friday run is short of
the following Monday by design and refusing on it would refuse every Friday:

```console
$ fbe calendar --hours 96
...
Coverage does not reach the end of the horizon Sun 20 Sep 12:00 +02:00
(beyond_horizon): covers through 2026-09-18T22:45:00+00:00.
```

A failed fetch is the one case where an empty page would read as good news, so
it names its category, says what the publisher said, and exits 1:

```console
$ fbe calendar --hours 24
Calendar fetch failed. fetch_failed: forexfactory returned the publisher's rate
limit page rather than the calendar. Their guidance is to download once a week
and work from the copy, so wait rather than retrying.
No window is reported, because an empty calendar and a failed fetch are
different facts and only one of them is quiet. Check both legs by hand before
trading.
```

Which releases are listed and which close the market are two questions.
`--impact` is the floor on the first, applied by the source. The second is
`calendar_guard.is_high_impact`, which also reads the trading plan's keyword
list, so a Medium-rated release with no keyword is listed and closes nothing,
and a Medium-rated CPI print closes the market at any floor. The windows are
therefore derived from a wider fetch than the list, at the lowest floor, from
the same cached payload.

`--format json` and `--format csv` carry both the events and the windows
whichever table `--blackouts` chose, with UTC ISO times that keep their
`+00:00`. CSV cannot nest, so events, windows and the coverage caveat share one
shape and a `kind` column says which a row is. The caveat is there because a
consumer reading window rows and nothing else would conclude the horizon was
covered.

### `fbe size`

Entry and stop are named options rather than positional arguments on purpose:
two bare numbers on a command line are easy to transpose, and a transposed stop
silently doubles the risk.

| Option | Default | Meaning |
|---|---|---|
| `PAIR` | required | Positional, market convention, for example `EURUSD`. |
| `--entry`, `-e` | required | Planned entry price. |
| `--stop`, `-s` | required | Stop price, placed beyond the trendline or channel. |
| `--conviction` | from the engine | Override when the technical setup is better or worse than the bias. A conviction of none exits 1 unless `--risk` is given: the ladder reads it as no trade. |
| `--direction` | from the stop | A check, not an override: a stop below the entry is a long, above it a short, and a `--direction` that disagrees is a usage error, because the two prices are probably swapped. Sizing against the engine's bias is allowed and the ticket says so. |
| `--balance`, `-b` | configured balance | Account balance. |
| `--risk`, `-r` | conviction-scaled | Risk fraction, for example `0.015`. Clamped to the band `RiskConfig` holds, with a warning on the ticket naming both ends. The parser refuses only a negative value; it does not restate the band, which it cannot read. |
| `--force` | off | Size anyway inside a blackout, or past the concurrent or correlated limit. Exits 3 without it. |
| `--format` | `table` | `table`, `json` or `csv`. |

```console
$ fbe size EURUSD --entry 1.0850 --stop 1.0888
EURUSD short, medium conviction, engine agrees

Balance          USD 2,000.00
Intended risk    1.50%  =  USD 30.00
Stop distance    38.0 pips
Pip value        USD 0.0001 per unit  (quoted in USD, no conversion)
Lots             0.07  (7,000 units, rounded down to the 0.01 step)
At risk          USD 26.60  =  1.33% of balance
Notional         USD 7,595
Calendar         clear: no high-impact window on either leg

Limits           journal data/journal/trades.jsonl does not exist: 0 open
                 records, a fresh install with no trades
  max_concurrent_positions  not performed  the open book is not known, so
                                           nothing was counted against the limit
                                           of 3
  max_correlated_exposure   not performed  the open book is not known, so the only
                                           exposure that could be totalled is the
                                           proposed position's own two legs, which
                                           is not an exposure figure; limit 4.0%
                                           per currency
  max_daily_loss            not performed  realised_pnl_today was not supplied, so
                                           nothing was compared against the limit
                                           of USD -80.00; 0.0 would have been a
                                           reading and None is the absence of one
  max_drawdown_pause        not performed  equity_peak was not supplied and nothing
                                           in this repository records a balance
                                           history, so the 10.0% pause was not
                                           compared against anything

Warnings
  broker:unconfirmed: generic-retail-micro is an unconfirmed profile. Its min_lot
  0.01, lot_step 0.01 and contract_size 100000 decide which pairs are tradeable
  and have not been checked against a broker contract specification; confirm them
  per docs/risk-and-execution.md section 7.
```

The terminal prints each limit and warning on one line. They are wrapped here to
fit the page. When the journal exists, the limits block opens with its path, the
time the file was last written and how many open records it holds.

The spot rate is the one input that may reach the network. The engine's view and
the calendar are read from the cache, so the ticket sizes against the view the
trader was looking at. `--offline` makes the rate cache only too. No source
supplies a rate into ZAR, so on a rand account every pair exits 1 naming the
missing rate rather than being sized at a guess.

Two warnings come from outside the sizing arithmetic. `engine:not_tradeable`
lists the reasons the engine would not trade the pair, thin data for one, and
`event:global` names an event with no single currency, such as a G20 summit.
Neither changes the exit code.

The limits block is read from the journal on every run. There is no flag to skip
it: `check_limits` can only compare against a book it is given, and a limit check
run with nothing to check against used to come back clear.

**All four limits read not performed, and that is the honest answer rather than a
gap.** The journal is a record of completed days. Trades are not written into it
by hand at entry; they arrive from the broker as a daily statement, so the file
is complete up to the last statement and blind to the book this trade is being
added to. Counting its open records would produce a number, and a number reads as
knowledge of what is open now. So the command prints what the file holds, the
path and the file's last write time, and passes not-tracked for the open book,
for the day's realised profit and loss and for the equity peak. Ruled on issue
#46. The write time is a fact about the file, not a coverage date: a file written
this morning may hold a statement covering the day before yesterday.

Each limit reads **clear**, **breached** or **not performed**, and not performed
is never printed as clear. All four are checked by hand against the broker
terminal today, per section 4 of `docs/risk-and-execution.md`. What would turn
them on is something that reads the daily statement into the journal, which is
not built.

A breach exits 3, ruled on issue #46, and `--force` covers the concurrent and
correlated limits but not the daily-loss and drawdown limits, which are the only
rule protecting the account from a bad day. No breach is reachable until
something supplies an input, so the row in the exit-code table above describes
behaviour that is decided and not yet executable. A limit reported as not
performed is not a breach and does not change the exit code.

An absent journal and an unreadable one are different facts and print
differently. No file is a fresh install with no trades. A file that will not
parse means the book is not known, which is not the same as empty:

```console
$ fbe size EURUSD --entry 1.0850 --stop 1.0888
...
Limits           journal data/journal/trades.jsonl could not be read (...), so
                 even the count for the days it covers is not known
  max_concurrent_positions  not performed  the open book is not known
  max_correlated_exposure   not performed  the open book is not known
  max_daily_loss            not performed  realised_pnl_today was not supplied
  max_drawdown_pause        not performed  equity_peak was not supplied
```

Two risk figures, and the second one is the real one. `risk_amount` is what the
1-2% rule intends; `realised_risk_amount` is what the position exposes once the
lot size is rounded down to a step the broker accepts. On an R2,000 account that
gap is routinely 10% or more, and an R-multiple measured against the intended
figure is overstated by exactly that ratio. Every money field on the ticket,
`Notional` included, is in the account currency.

```console
$ fbe size USDJPY --entry 147.20 --stop 147.90
Refusing to size: USD CPI m/m at 2026-09-09 14:30 SAST puts USDJPY in a news
window, and the plan says to stand aside around high-impact news.
Re-run after 15:30 SAST, or pass --force if you are deliberately trading the event.
(exit 3)
```

### `fbe report`

| Option | Default | Meaning |
|---|---|---|
| `--asof` | today | Point-in-time cutoff. |
| `--out`, `-o` | the configured `reports_dir` | Output directory for both files. Created if absent. |
| `--compare` | `last` | Diff baseline: `last`, `none`, or a path. |
| `--stdout` | off | Print the Markdown instead of writing a file. |

```console
$ fbe report
Wrote data/reports/bias-2026-09-09.md (14.2 KB)
Compared against bias-2026-09-08.json: 1 direction flip, 2 shortlist changes.
```

The baseline is named by its sidecar, because the sidecar is what was read.
`--compare last` takes the newest report carrying an earlier as-of date than
this run's, so a second run on one morning diffs against yesterday rather than
against its own first output. A path that does not exist is refused rather than
treated as no baseline: a run that asked for a specific baseline and printed
"no baseline report" would read as a first run rather than as a typo.

`--out` defaults to the configured reports directory rather than to a literal
path, so moving the data tree moves the reports with it.

Three things are thin until the layers behind them land, and each says so on the
page rather than rendering empty. The calendar lists the day's qualifying
releases when the run is for today and the feed could be read, and is empty
otherwise, and the warnings carry one line per run
saying the blackout filter and the 24-hour conviction cap did not run. Shortlist
entries carry no size, because a size needs an entry and a stop from the chart,
and each entry names the `fbe size` call that would attach one. They carry no
written reasoning either, because nothing produces one yet, and the entry says
that rather than leaving a blank paragraph under its heading.

`fbe report` writes nothing and exits 1 when every currency scored on no usable
data, which is the same condition `score` and `bias` exit 1 for. They print
their rows first, because the rows carry the reasons. This one does not write,
because the file is the committed audit trail and it is also tomorrow's
baseline: a report of an outage becomes a one-day fundamental move on every
currency the next morning.

An unquoted date in a `data/manual/*.yaml` `meta` block stops the report being
written, with a message naming the key. JSON has no date, so one written out
would read back as text and the sidecar would no longer reconstruct the run.
Quote it. `fbe score` and `fbe bias` are unaffected.

Coverage and agreement are floored on the page, not rounded, which is what
`fbe score` and `fbe bias` do in the terminal. Both flatter the run when
rounded up.

### `fbe dashboard`

| Option | Default | Meaning |
|---|---|---|
| `--asof` | the latest report on disk | Which run to render. |
| `--out`, `-o` | `data/reports/dashboard-YYYY-MM-DD.html` | Output file, dated by the report it renders. |
| `--compare` | `last` | Diff baseline, same values as `report --compare`. |
| `--open` / `--no-open` | no-open | Open the result in a browser. |

```console
$ fbe dashboard --open
Wrote data/reports/dashboard-2026-09-09.html (27.2 KB)
Checked against the publishing constraints: no violations.
```

This command renders a report that already exists and computes nothing. The
committed Markdown and this page are two views of one run rather than two
readings of one date taken at different times, and only one of those can be the
record. `--asof` therefore names a run that was already written: it selects, it
does not recompute, and asking for a date with no report is refused rather than
answered by scoring that date now.

The default is the latest report rather than today's, because today's does not
exist until `fbe report` has run and this is the command opened on a phone
mid-session. A page from this morning is worth more there than a refusal saying
the day's run has not happened yet. The output file is named after the run it
renders for the same reason: rendering an older report does not overwrite the
current page.

A `--compare` path whose sidecar does not exist exits 2, the same as it does on
`fbe report` and for the same reason: a run that named a baseline and got a page
with no diff on it reads as a first run rather than as a typo.

Everything that goes wrong here exits 1 with a message, never a traceback, and
the distinction between them is in the message rather than in the code. There is
no report to render, which names the date or the directory and the command that
fills it. The sidecar exists and cannot be read as a report, which says what is
wrong with it: existing and readable are different questions, and a file written
by another version or half-copied passes the first. The reports directory holds
a file matching the sidecar glob with no date in its name, which is refused
loudly rather than skipped, because skipping it makes the newest report depend on
what else is in the directory. The rendered page breaks a publishing constraint,
which lists every violation so the page can be fixed in one pass. Or the
destination cannot be written. All of them mean the command ran and there is
nothing here that should be published, which is what code 1 says. None is a usage
error and none is a guard rule refusing a trade.

The page names its own provenance on the console as well as in its header: the
as-of date of the run and when that run was generated. `fbe report` exits without
writing on an empty cache, so a week of failed refreshes leaves the newest report
where it was and this command renders it without complaint. The file name carries
the date and `--out` takes even that away, so the line is the only thing left
saying how old the page is.

When the run was scored under a different config digest from the one in force
now, that is said too. The page is coloured on today's bands and every conviction
on it was graded under the ones that were current when it was written, so a
cell's colour and the conviction beside it can disagree. It is a warning rather
than a refusal: the report is still the best record of that day.

Nothing is written in either case, and an existing page is left alone. A file on
disk is the file the owner opens, it carries no sign of having failed a check,
and yesterday's page is worth more than a blank one. The page is put in place by
rename, so a reader finds either the previous file or the whole new one, never
half of the new one.

### `fbe journal add`

The engine's bias for that pair on that date, its conviction and the config
digest are attached automatically. That is the point: months later the journal
should be able to say whether the losing trades were the ones taken against the
engine, the ones taken against the plan, or neither.

Attached from a run of the chain over the cache as it stands now, cut off at
that date. For a trade recorded the same session that is the run the trader was
looking at. For one backfilled a week later it is the chain's reading of that
date today, because the sources serve their current revisions and the
normalisation is cross-sectional over whatever the cache holds. Record the
trade when you take it.

A run that found nothing is refused rather than recorded. An empty cache scores
every currency at zero and still produces a row for every pair, so the record
would land complete, with both composites at zero and a conviction of none, and
read afterwards as an engine with no opinion rather than as an outage.

| Option | Default | Meaning |
|---|---|---|
| `PAIR` | required | Positional, market convention. |
| `--direction`, `-d` | required | `long` or `short`, on the base currency. `neutral` is refused: it is the engine's way of saying it has no side, not a position an account can hold, and recorded it would price a long as a short. |
| `--entry`, `-e` | required | Fill price. |
| `--stop`, `-s` | required | Stop price at entry. |
| `--exit`, `-x` | open | Exit price. Omit while the trade is still open. |
| `--lots` | required | Size actually traded, in lots. No default: the record's money figures come from it, and sizing the trade here would put a position in the book the account never held. |
| `--opened` | now | `YYYY-MM-DD` or `YYYY-MM-DD HH:MM`, read as UTC. Without `--ticket` it also fixes the trade id, which a correction has to repeat. |
| `--ticket` | none | The broker's ticket, used as the trade id. Without it the id is the pair and the minute opened, which two trades in one pair and one minute share, so the second overwrote the first (#348). |
| `--target` | none | Take-profit level as planned. |
| `--closed` | now | Exit fill time, same formats, recorded only with `--exit`. |
| `--setup` | none | Technical setup label, for example `channel-low-bounce`. |
| `--followed-plan` / `--broke-plan` | followed | Whether the trade obeyed the plan, independent of whether it made money. |
| `--note`, `-m` | none | Free text for the lesson or the context. |
| `--tag`, `-t` | none | Repeatable label for grouping in review. |

```console
$ fbe journal add EURUSD -d short -e 1.0850 -s 1.0888 -x 1.0791 \
    --lots 0.07 --setup trendline-break-retest --followed-plan \
    -m "Waited for the retest instead of chasing the break."
Recorded EURUSD short, 0.07 lots, 38.0 pip stop.
No money figures: no rate from USD to ZAR: neither a direct quote nor a single
hop through USD could be built. [...] Risk, outcome and R are recorded as
absent rather than with a guessed rate.
Engine that day: short, medium conviction, spread -2.31. Aligned.
```

The bracket stands for two things the command prints and this page leaves out:
the list of symbols `fbe.risk.pip_value` looked for before it gave up, and the
sentence after it telling you to supply one of them and not to substitute a
rate of 1.0, a stale rate or a wider search. Both console blocks here are
wrapped to fit the page: the command prints each line unwrapped.

That is the ZAR account, and it is what the owner sees today. The engine has no
rate into ZAR, so the position cannot be valued in the account currency and the
money fields are recorded absent rather than guessed. See the risk section of
`docs/risk-and-execution.md` for why that is a data gap and not a defect in this
command.

On an account denominated in the pair's quote currency, where no conversion is
needed, the same trade prints the money instead:

```console
Recorded EURUSD short, 0.07 lots, 38.0 pip stop.
USD +41.30, +1.55R against the realised risk of USD 26.60, not the intended
USD 30.00.
Engine that day: short, medium conviction, spread -2.31. Aligned.
```

The second line is the whole reason the R-multiple is defined the way it is. At
MEDIUM the ladder asks for 1.5% of a 2,000 balance, which is 30.00, and a 38 pip
stop turns that into 0.0789 lots. The broker's 0.01 step rounds it down to 0.07,
so 26.60 is what the account actually carried. Dividing by 30.00 would report
+1.38R for a trade that earned +1.55R.

A second add carrying the same `--opened`, or the same `--ticket` where the
first carried one, records the close, and the line that survives keeps the bias
recorded at entry rather than re-deriving it. Its last
line then reads `Engine at entry, carried: medium conviction, spread -2.31`,
without the engine's own side, because the record does not store it. A
correction that changes `--direction` is refused for the same reason.

### `fbe journal import`

Reads the broker's open-positions export into the journal (#348). The owner
places every trade by hand, and the export carries the ticket, open time, side,
size, symbol and entry, but not the stop loss or take profit, which the platform
shows on screen and does not export. So the command reads the file and asks for
those, one trade at a time.

| Argument | Meaning |
|---|---|
| `PATH` | The open-positions CSV as downloaded. Its header must be exactly `ticket,opening_time_utc,type,original_position_size,symbol,opening_price,commission`. |

- **The header is the contract.** A file whose header differs is refused before
  anything is asked, naming the missing and unexpected columns, so a renamed
  column can never be read as a price. So is a row whose symbol is not one of
  the 28 pairs, or whose `type` is neither `buy` nor `sell`, naming the row.
- **The symbol loses its account suffix**: `EURAUDm` is `EURAUD`. `buy` is long
  and `sell` is short, on the base currency. The open time is read as UTC.
- **The ticket is the trade id.** A trade already in the journal is skipped, so
  the command is safe to run on every new download.
- **Enter at the stop prompt skips a trade**, to be asked again on the next
  import. A stop on the wrong side of the entry, above a buy or below a sell, is
  refused and asked again.
- **The risk is shown before anything is saved**: the stop in pips, and when the
  cache holds the rate into the account currency, the amount and its share of
  the balance, so a mistyped stop is visible.
- **Each trade is recorded through the same path as `fbe journal add`**: the
  bias at entry, the entry-time news check, the account currency and the
  broker. Imported trades are recorded as having followed the plan, which is
  what `journal add` assumes too. Record a plan break with `fbe journal add
  --ticket <ticket> --broke-plan` and the same details.

```console
$ fbe journal import open-positions.csv
2 open positions in the file, 0 already in the journal.

EURAUD sell 0.01 at 1.61196, ticket 1000000003, opened 2026-10-06 18:43 SAST
  Stop loss (Enter to skip this trade): 1.61500
  1R = 30.4 pips. The amount it risks is not known from the cache.
  Take profit (optional): 1.60500
Recorded EURAUD short, 0.01 lots, 30.4 pip stop.
No money figures: no rate from AUD to USD: [...]
Engine that day: short, low conviction, spread -1.76. Aligned.

USDJPY buy 0.01 at 158.062, ticket 1000000002, opened 2026-10-06 17:37 SAST
  Stop loss (Enter to skip this trade):
  Skipped. It will be asked again on the next import.
```

That run used made-up tickets against the cache of 2026-10-07, which held no
AUD to USD rate, so the risk line gives pips only. With the rate in the cache it
continues with the amount in the account currency and the share of the balance.

Closing trades from the broker's closed-positions export is not here yet. It
waits for that file's format.

### `fbe journal review`

Reports the plain performance numbers, then the two splits that actually change
behaviour. A losing week where every trade followed the plan and the bias is a
model problem. A winning week full of trades that broke the plan is a discipline
problem waiting to become a loss.

| Option | Default | Meaning |
|---|---|---|
| `--days`, `-d` | `7` | Window back from today. |
| `--pair`, `-p` | all | Repeatable pair filter. |
| `--tag`, `-t` | all | Repeatable tag filter. |
| `--open-only` | off | Only trades with no exit recorded. |
| `--format` | `table` | `table`, `json` or `csv`. |

```console
$ fbe journal review --days 7
7 days to 2026-10-06: 5 trades, 4 closed, 1 open

Closed P&L  ZAR +30.00   Win rate 50% (15% to 85%)   Average +0.38R   4 trades  record
R-multiples are measured against realised risk, after lot rounding.

Followed the plan   3 trades   ZAR +50.00    avg +0.83R  record
Broke the plan      1 trade    ZAR -20.00    avg -1.00R  record
With engine bias    3 trades   ZAR -10.00    avg -0.17R  record
Against the bias    1 trade    ZAR +40.00    avg +2.00R  record

By conviction
high    1 trade    win 100% (21% to 100%)   avg +1.50R  record
medium  2 trades   win 0% (0% to 66%)       avg -1.00R  record
low     1 trade    win 100% (21% to 100%)   avg +2.00R  record

Every row marked record rests on fewer than 30 closed trades: a record of what happened, not evidence about what will.

Open: EURGBP long from 1.0850, stop 1.0825, opened 2026-10-05.

Discipline flags
- against_bias: entered USDJPY long against the engine's lean, flagged so the overrides can be counted and read as their own group
```

Every statistic comes from `fbe.journal`: `summarise` for the opening line,
`evaluate_by_plan` and `evaluate_by_bias_agreement` for the two splits,
`evaluate` for the conviction bands and `discipline_flags` for the flags. The
command selects the trades and formats what it is given, and computes nothing
itself (#265). `--days` keeps trades opened in the window, and `--pair`, `--tag`
and `--open-only` narrow that further.

Every row carries its trade count, and a row resting on fewer than thirty closed
trades says `record`: what happened, not evidence about what will. On a journal
that started this month, that is every row. The win rate carries the interval
around it, because three winners from four could come from a 30% trader or a
90% one. `ZAR unknown` replaces a money total whenever any trade in the row has
no realised rand figure, because a sum of the rest would read as the total.

An empty journal prints one sentence saying so, and so does a window with no
trades in it. Both exit 0, and neither prints a zero that could read as a
result. `--format json` and `--format csv` carry the same figures as the table.

### `fbe evaluate`

Reports what the forward bias record says, and whether it says anything. Twenty
eight pairs are recorded every morning and a handful are traded in a week, so
the bias record carries far more evidence than the journal does, and it is the
only route to an answer this side of years.

Hit rate and average realised move are reported by conviction band, by recorded
direction and by pillar agreement, each with the number of observations behind
it and a Wilson interval around it, from `journal.hit_rate_interval`. The
journal is split the same way on whether the trade agreed with the bias.

Three things the output does that a reader should rely on:

- **The pairs the engine put at `NONE` are their own group.** They are the
  control. If they perform like the backed bands then the conviction ladder
  separated nothing, and the two rows sitting next to each other is how that
  becomes visible.
- **A group under thirty independent windows is marked as a record rather
  than evidence**, in its own row and in a sentence above the tables. On a
  record that began this month that is most of them, so the marking reads as
  the normal case rather than as an alarm.
- **Evidence is counted in windows, not rows.** A window is a report's as-of
  date taken greedily from the earliest, each at least `horizon_days` after the
  last one taken, so no two windows share a day of price. One report adds 28
  rows that are one view of eight currencies, and daily reports under a ten
  day horizon share nine days of price with the next. Counted as rows, two
  mornings clear thirty, and five mornings calling the dollar short in a
  fortnight the dollar fell would print as a finding. Counted as windows, that
  is one. Row counts are still printed, as `n`, and are not evidence. The
  journal split is the exception: it counts closed trades, the unit
  `journal.EVIDENCE_THRESHOLD_TRADES` was set in.
- **It can conclude that nothing separated from chance**, and says so in those
  words. A group is named as separating only when its whole interval sits above
  50% and it clears the evidence threshold in windows: Wilson's lower end at
  five wins from five is about 0.57, so a rule reading the interval alone would
  announce a finding from five rows.

A hit is judged against the sign of the recorded spread rather than against
`Direction`. The two agree wherever the engine graded a direction, because
`bias.direction_for` reads the same sign, and the spread is what lets the
`NONE` control have something to have been right about. The average move is
measured in the direction the call pointed, so a right short and a right long
reinforce rather than cancel.

Rows from more than one config digest are pooled and the mixture is named at the
top of the output. Splitting a record this young by digest leaves every bucket
below the point of being reportable, and cross-sectional scores depend on the
weights that made them, so the caveat is loud instead.

| Option | Default | Meaning |
|---|---|---|
| `--reports` | configured reports directory | Directory of dated sidecars. |
| `--journal` | the packaged journal path | Journal file for the alignment split. |
| `--format` | `table` | `table`, `json` or `csv`, all carrying the same figures. |

Prices are daily FRED fixings for the seven dollar pairs, one request per series
over the whole window from the day after the earliest as-of to the latest as-of
plus `horizon_days`, clipped at today. The run is online unless `--offline` or
`data.offline` says otherwise; offline, the cache has to hold that window.

Exit codes: 0 when an evaluation was produced, including one that concluded
nothing separated. 1 when the reports directory is absent or empty, when the
forward prices could not be read (no FRED key, a failed request, or a cold
cache on an offline run, named on stderr), and when no report's window could be
priced, which is the ordinary state while the newest
reports are younger than `horizon_days`. Zeros printed for an unmeasurable
record would read as a model that called nothing right, which is a different
fact. Problems from the join go to stderr, so a redirected JSON or CSV stays
machine readable and a dropped day still reaches the reader.

```console
$ fbe evaluate
Forward record: 84 rows, 81 carrying a call, from 1 independent windows.
Every figure below 30 independent windows is a record of what happened, not
evidence about what will. A window is a report at least the horizon after the
last one counted, because one morning's 28 pairs share eight currencies and
reports a day apart share most of their prices. On a record that started this
month that is most of them.

By conviction
  group                                 win    n     hit      95% interval    avg move
  high                                    1    9   55.6%    26.7% to  81.1%      0.112%  record only
  medium                                  1   17   47.1%    26.2% to  69.0%     -0.051%  record only
  none                                    1   55   50.9%    38.0% to  63.7%      0.004%  record only

No group separates from chance on this record: every interval includes 50%, or
the group holds too few independent windows to say. That is a result, not a
missing answer.
```

The figures in that block are a layout, not a measurement. Nothing in this
repository has been evaluated against out-of-sample returns yet, and this
command is the thing that will do it.

## The report

`fbe report` writes two files per run: `data/reports/bias-YYYY-MM-DD.md` and
`data/reports/bias-YYYY-MM-DD.json`. The Markdown is for reading. The JSON is
the serialised `BiasReport` and is the only thing `--compare` reads back, so the
layout of the Markdown never becomes load-bearing.

Both files are written or neither is. Writing the Markdown alone fails silently:
every run succeeds, `--compare last` still finds a report, and the what-changed
section is empty forever with nothing raising to say why.

Sections, in order:

1. **Header.** As-of date, generation time, config digest, pillar weights.
2. **Currency ranking.** Composite, rank, dispersion, coverage, pillar columns.
3. **Pair matrix.** The 8x8 grid, then the same pairs as a ranked list.
4. **Tradeable shortlist.** Each idea with its reasoning, the pillars carrying
   it, the size if one is attached, and any blackout.
5. **Calendar and blackouts.**
6. **Data coverage and warnings.**
7. **What changed since the last run.**

### A blocker true for every pair is a run condition

A blocker carried by all 28 pairs is one fact about the run, not 28 facts about
pairs. It is printed once, in the header, and not repeated on the rows. A
blocker carried by some pairs stays on those rows, where it is telling the
reader something that separates them.

For each blocker kind present, the report gives the count against the total, so
`event:unchecked` on 3 of 28 and the same key on 28 of 28 read differently
without anyone counting rows.

**The all-rows test is strict.** 27 of 28 is not every pair, and stays per row.
A threshold here would be a free parameter deciding what the reader is not
told, and the pair that differs from the other 27 is the one worth seeing.

The vocabulary being counted already exists and this rule adds nothing to it.
`BLOCKERS` in `src/fbe/bias.py` maps every blocker string `apply_filters` can
append to whether it blocks the trade, and the two suffix conventions sit beside
it: `UNCHECKED_SUFFIX` for a check that never ran, `UNKNOWN_SUFFIX` for a check
that ran and could not tell. Counting how many rows carry a given key is
arithmetic over the `PairBias.blockers` lists and needs no new field and no new
type.

This is the converse of rule 3 in
`docs/decisions/0002-representing-not-known.md`, which says a marker that is not
rendered does not exist. A marker rendered so often that it stops being read
arrives at the same place by the opposite route, so the two are read together.

What this rule does not do: it changes how a gap is printed, and nothing else. A
report reading "calendar unchecked, 28 of 28" is a run with no calendar, exactly
as it was before. ADR 0002's own warning, that a visible marker can feel like a
fix while the integration behind it is still missing, applies to this rule more
than to most.

### Why reports go to disk

A bias call you cannot audit a week later is worthless. When a trade goes wrong
the only useful question is which part was wrong: the fundamental call, the
conviction on it, the size, or the entry. That cannot be answered from memory,
and it cannot be answered from a terminal window that was closed on Tuesday.
Markdown because it stays readable in ten years, diffs cleanly, and opens
anywhere.

The files are meant to be kept alongside the code, and a report is only
meaningful together with the config digest that produced it. Re-weighting the
pillars changes every future call, and without the historical files there is no
way to tell whether the model improved or simply started agreeing with a
different set of trades.

`data/reports/` is committed for this reason, as `CLAUDE.md` sets out. A report
is precisely what cannot be reproduced later: macro series get revised,
cross-sectional scores depend on the rest of the universe on the day, and the
weights may have changed since. Re-running last week's date does not recover
last week's call.

### Why the diff is its own section

The diff between two runs is often more informative than either run alone.
A JPY composite of -1.18 says little on its own. The same -1.18 after -0.15
yesterday says something repriced overnight, which is the difference between a
number to note and a chart to open. Fundamentals move slowly, so any large
one-day move in a score is either news worth trading or a data error worth
fixing, and both deserve to be pointed at rather than left to be spotted.

A worked example of a useful diff:

```markdown
## 6. What changed since the last run

Against 2026-09-08:

| CCY | Then  | Now   | Delta | Rank   |
|-----|------:|------:|------:|--------|
| JPY | -0.15 | -1.18 | -1.03 | 4 to 8 |
| USD | +1.20 | +1.42 | +0.22 | 1 to 1 |
| GBP | +0.68 | +0.31 | -0.37 | 2 to 3 |

Direction and conviction moves:

- USDJPY: long to long, medium to high
- AUDJPY: short to long (flip), low to medium
- GBPUSD: short to short, high to medium

Entered the shortlist: USDJPY, NZDUSD

Left the shortlist:
- GBPJPY: conviction fell to low after GBP coverage dropped to 86%

New warnings:
- forexfactory unreachable, calendar is 19 hours stale
```

Three things fall out of that block that no single run shows. JPY moving -1.03
in a day is not a fundamental move, it is the monetary pillar repricing on a BoJ
signal, so the first thing to check is whether the input is real. The AUDJPY
flip is a change in the story rather than in a number, which is why flips are
called out explicitly. And GBPJPY left the shortlist for a data reason, not a
market reason, which means nothing about GBPJPY actually changed.

When the config digest differs between the two runs, the diff says so and
reports the deltas as not comparable. Re-weighting moves every currency at once,
and reading that as a market move is the fastest way to talk yourself into a
trade that is not there.

## The dashboard

One HTML file, built by `fbe dashboard`, holding the same run as the report and
laid out for a phone. It exists because most of the trading day happens away
from the terminal: the pre-market work produces a bias, and four hours later the
only question is what the bias was and whether the window is clear.

### Layout

Single column, in the order the trading day needs it:

1. **Header.** As-of date, generation time, config digest, theme toggle.
2. **Currency ranking** as a horizontal bar ranking, strongest at the top, bars
   growing left and right from a centre zero line, drawn against the widest
   score in the run so a quiet day is legible rather than flat. Diverging by
   sign, because the sign is the whole message. Every bar prints its own
   number, so nothing is carried by width alone.

   A row below full coverage is faded and prints the share of pillar weight
   that had data. A row the run could not score at all gets no bar and says so:
   drawn at the centre line it would be indistinguishable from a currency the
   model placed at the middle of its band, which is the opposite fact.
3. **The 28-pair matrix** as a heatmap, base down the rows and quote across the
   columns, cell colour by spread. Diverging scale centred on zero with a
   neutral grey midpoint, so a near-zero cell reads as "no view" rather than as
   a weak signal. Every cell prints its own spread and the pair detail below
   lists all 28 with the same numbers, so no value is available only through
   colour.

   The diagonal prints `.`, the same placeholder the `--matrix` view uses: a
   currency has no bias against itself and `0.00` there would read as the
   engine finding two economies level.

   A cell is faded when either leg scored below full coverage and outlined when
   the pair carries a marker of its own. Marked rather than blocked: three of
   the kinds in `fbe.bias.BLOCKERS` record a check that did not run rather than
   a refusal, and a cell drawn as blocked for one of those says the engine
   refused the pair. A leg the run holds no score for is neither mark: unknown
   coverage and reduced coverage are different facts, the cell has room for one
   mark, and the pair detail says which of the two this is.
4. **Pair detail**, one disclosure per pair, widest spread first, opening to
   the seven pillar scores on both legs, the difference each pillar makes to
   the spread, and the observations behind them with their period, release date
   and series id. This is the Phase 5 criterion that the dashboard shows its
   working.

   Each series shows once, at its newest reading: the latest period, then the
   latest revision of it. A pillar's inputs hold every reading it consumed,
   which on a live run is years of daily data, and listing all of it for both
   legs of 28 pairs took the 2 October 2026 page to 107 MB and over the size
   ceiling. A row that left readings out says how many, and the JSON sidecar
   still holds every one.

   A pillar the run could not score on a leg prints `.` rather than `0.00`, for
   the reason the diagonal does. Native `<details>` rather than script, so the
   panel opens on a page whose script was blocked; the data is inlined at build
   time and nothing is fetched when it opens.

   Pairs are in market convention here while the matrix mirrors half its cells,
   so one pair has one panel rather than two that differ only in sign.
5. **Shortlist as cards**, one per idea: pair, direction, conviction, reasoning,
   size if attached, blackout if any. Cards rather than a table because this is
   the part read on a phone at arm's length.
6. **Calendar strip.** A 24 hour axis from the run's generation time, with
   blackout windows shaded, events ticked and the current time marked, so "is
   the window clear" is answered by looking rather than by reading. The event
   list under it carries the same releases, because a band is thin on a phone
   and a value only available by hovering is a value a phone cannot read.

   Every time on this page prints its zone. The instants are aware UTC and the
   page is read away from the machine that built it, where nothing else on
   screen fixes the zone: a bare `13:00` read in Johannesburg stands aside two
   hours late. The page prints SAST, the owner's zone, through
   `fbe.clock`, and so do the report and every command but `fbe calendar`,
   which prints the machine's own zone with its offset. Stored files stay in
   UTC: the JSON sidecar, the journal and the `--opened` and `--closed`
   options.

   **An empty strip is not a clear strip.** The windows are drawn from the
   events the run held, and a run whose calendar was not consulted, or was
   consulted and could not answer, holds none. Both states are named above the
   strip with the number of pairs carrying them, read from the pairs' own
   `event:unchecked` and `event:unknown` markers, because a `BiasReport` holds
   its pairs and not the `CalendarCoverage` behind them. An unknown marker
   carrying no reason says so rather than printing an empty one. A run whose
   calendar answered carries no caveat at all: a caveat on every page is a
   caveat nobody reads.
7. **Coverage, warnings and the run-to-run diff** in the footer. Both matter and
   neither should be the first thing on the screen.

Colour and layout follow the repository's data visualisation conventions: a
diverging pair with a neutral grey midpoint for signed values, never a rainbow
and never a hue at the midpoint; categorical hues in fixed order, never cycled;
text in text tokens rather than in a series colour; dark mode chosen against the
dark surface rather than flipped automatically; and a legend plus a table view
so nothing is carried by colour alone.

### A blocker true for every pair is a run condition

The same rule the report follows, set out with its reasoning under "The report"
above. A blocker carried by all 28 pairs is printed once, in the header, and not
repeated on the cards or in the matrix. A blocker carried by some pairs stays on
those. Each blocker kind present carries its count against the total, and the
all-rows test is strict: 27 of 28 stays per row.

It matters more here than in the report. This is the layout Phase 5 asks to be
readable at arm's length on a phone, and two or three markers repeated down 28
rows is the density at which the morning review carries on in form and stops in
substance.

The run conditions render in the header as one line per kind, `kind, n of 28`,
ordered by how many pairs carry each. A kind on every pair is not repeated on
the cells; a kind on fewer stays on the cells it belongs to and is named again
in that pair's detail. `fbe.bias.kind_of` maps an emitted marker back to its
kind by longest matching prefix, so `event: Core CPI at 12:30` counts as
`event` and `event:unchecked` counts as itself rather than as a hard block.

**The cards are the half of this rule the dashboard does not yet follow.** A
shortlist card still lists every marker its pair carries, including one the
whole run carries. The shortlist is a handful of cards rather than 28 rows, so
the density argument above does not reach it, and
`tests/test_blockers.py::test_the_dashboard_says_an_unchecked_marker_was_not_checked`
pins the card's label on a single-pair run, where every marker is carried by
every pair. Whether the rule should reach the cards, and what that test should
then say, is a decision rather than an oversight and is recorded here as one.

### Publishing constraints

The file is built to be published as a hosted artifact page and opened on a
phone. That sandbox enforces the following, and a violation fails silently at
view time, leaving a blank panel rather than an error.
`fbe.dashboard.build.check_constraints` checks the rendered output and
`build_dashboard` refuses to write a page that breaks one.

- **One file, no external assets.** Scripts only from `cdnjs.cloudflare.com` or
  `cdn.jsdelivr.net/npm/`; stylesheets only from `fonts.googleapis.com` with
  their font files from `fonts.gstatic.com`. Everything else is blocked:
  external images, other stylesheets, `fetch`, `XHR`, WebSocket. Inline all CSS
  and JS, embed any image as a `data:` URI. In practice the page needs no
  external script at all: the charts are inline SVG and CSS built from the
  report.
- **Real fallback stacks on any web font**, because the font request can fail
  while the page still renders.
- **Theme-aware in three states.** The full light palette is defined as CSS
  custom properties on bare `:root`. The dark values are redefined inside
  `@media (prefers-color-scheme: dark)` guarded as
  `:root:not([data-theme="light"])`, and again under `:root[data-theme="dark"]`
  so the toggle wins in both directions. No colour gets its only definition
  inside a media or `[data-theme]` block, and `body` sets an explicit background
  token: the host paints its own ground behind a transparent body, which then
  inherits the wrong theme.
- **Responsive to 400px** with at least a 16px side gutter and no horizontal
  page scroll. The gutter is set once as `padding-inline` on one wrapper, with
  vertical padding as `padding-block` so a shorthand can never zero the sides.
  The pair matrix is wider than a phone, so it lives in its own
  `overflow-x: auto` container and scrolls on its own.
- **Under 16MB rendered**, `data:` URIs included. A G10 run is a few tens of
  kilobytes of numbers, so the only way to approach that ceiling is by embedding
  raster images. Do not embed raster images.

## Where things live

| Path | Contents |
|---|---|
| `src/fbe/cli.py` | The `fbe` command surface. Entry point `fbe = "fbe.cli:app"`. |
| `src/fbe/report.py` | Markdown rendering, `ReportDiff` and `diff_reports`. |
| `src/fbe/templates/report.md.j2` | The report template. |
| `src/fbe/dashboard/build.py` | Dashboard rendering and the constraint check. |
| `src/fbe/dashboard/templates/dashboard.html.j2` | The dashboard template. |
| `data/reports/` | Dated Markdown reports, their JSON sidecars and built dashboards. Committed. |

Templates ship inside the package rather than at the repo root, so a report
renders identically from a checkout and from an installed wheel.
`fbe.report.build_context` builds the variables both templates render against,
which is what keeps the two views from drifting apart.
