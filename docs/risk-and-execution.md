# Risk and execution

This is the operator's document. It covers how a bias becomes a ticket: what to
risk, how many units that is, which trades the limits refuse, when to stand
aside for news, and what to write down afterwards.

The engine never sends an order. It produces a directional lean and a size. The
entry stays where the trading plan puts it, on the trendline or channel touch on
the 1h and 4h charts.

Everything here assumes the plan's account: R2,000, ZAR denominated, 1-2% risk
per trade, which is R20 at 1% and R40 at 2%.

---

## 1. Why pip value is the hard part

The account is in rand. The tradeable universe is 28 G10 crosses. Not one of
them has ZAR on either leg.

That means every position's risk is created in a foreign currency and has to be
carried back to rand before it can be compared to the R20-R40 band. A EURUSD
position earns and loses in dollars. A USDJPY position earns and loses in yen.
Neither is directly comparable to a rand risk budget.

There are three cases in general, and this account is always in the third.

| Case | Example | Conversion |
|---|---|---|
| Quote currency is the account currency | USD account, EURUSD | None needed |
| Account currency is the base of the pair | USD account, USDJPY | Divide by the pair's own price |
| Account currency is in neither leg | **ZAR account, any G10 cross** | Multiply by a third rate: quote currency to ZAR |

The third case needs market data the pair itself does not supply.

### Finding that third rate

`convert_rate` resolves it in a fixed order, first match wins.

1. **Identity.** Same currency both sides, factor 1.0. The only time this module
   ever produces a 1.0.
2. **Direct.** `USDZAR` is present, so USD to ZAR is 18.50.
3. **Inverted.** `ZAR` to `USD` is `1 / 18.50`.
4. **One hop through the US dollar.** Tried only when neither direct form
   exists.

Rule 4 is not an edge case on this account, it is the normal route. A feed that
gives you `{"USDZAR": 18.50, "USDJPY": 155.00}`, which is exactly what the
pre-trade checklist asks for, has no `JPYZAR` and no `ZARJPY`. Rules 2 and 3
both miss. Rule 4 resolves JPY to USD as `1 / 155.00`, then USD to ZAR as
`18.50`, and multiplies:

```
JPY to ZAR = 18.50 / 155.00 = 0.119355 rand per yen
```

The pivot is the dollar because it is the one currency with a liquid quoted leg
against every G10 currency **and** against the rand. Your feed will have
`USDZAR`. It will not have `ZARCHF`.

No second pivot is attempted. If a one-hop dollar route cannot be built, the
rate set is not fit for sizing the trade and `convert_rate` raises
`MissingRateError`. It does not fall back to 1.0, it does not reuse a stale
rate, it does not carry forward the last successful conversion.

The reason is worth being blunt about. A wrong conversion factor produces no
visible symptom. The size function still returns a number, the ticket still
fills, the stop still sits exactly where the chart said it should. The only
thing that changes is how much money is at risk, and nothing on the screen
reports it. Treating a missing USDZAR as 1.0 would size roughly eighteen times
too large, turning a 1% trade into an 18% trade, on every trade, until someone
noticed. A loud failure that refuses to size the trade is the only acceptable
behaviour.

`position_size` refuses six malformed inputs for the same reason: an entry or
a stop that is not a finite positive price, a lot step that is not positive, a
pair that is not six characters, a supplied `risk_fraction` that is not finite,
and a balance that is not a finite positive amount. None is a fact about the
trade, so none comes back as a warning. A malformed input has no size to
describe and no refusal to report: it is a mistake in what was handed to the
function, and the caller is the one who can fix it.

The balance is the newest of the five and nothing else checks it.
`Config.validate` does not, so `RiskConfig(account_balance=0.0)` is
constructible, and unchecked it reaches `realised_risk_fraction` as a
denominator. It is checked in the same place as the prices, before anything is
computed, so an operator with a bad balance and an incomplete rate set is sent
to the config rather than to the rates.

---

## 2. Position sizing, worked with real numbers

The formula, in one line:

```
units = risk_amount / (stop_distance_in_pips x ZAR value of one pip per unit)
```

Rates used in both examples, which you must replace with live rates:

* USDZAR = 18.50
* USDJPY = 155.00
* Contract size = 100,000 units per standard lot

### Example A: EURUSD long, 1% risk

Setup: price has broken above a descending trendline on the 4h and retested.
Entry 1.0850, stop 1.0825, just beyond the retested line. Target 1.0925 at the
prior swing high.

1. **Risk amount.** R2,000 x 0.01 = **R20.00**
2. **Stop distance.** (1.0850 - 1.0825) / 0.0001 = **25.0 pips**
3. **Pip value per unit.** The quote currency is USD, so one pip on one unit is
   0.0001 USD. Convert to rand at USDZAR:
   0.0001 x 18.50 = **R0.00185 per pip per unit**
4. **Units.** 20.00 / (25.0 x 0.00185) = 20.00 / 0.04625 = **432.4 units**
5. **Lots.** 432.4 / 100,000 = **0.0043 lots**

Now the broker gets a say. If the minimum is 0.01 lots, which is 1,000 units,
this trade **cannot be taken**. Not "round up to the minimum": at 1,000 units
the same 25 pip stop costs 1,000 x 0.00185 x 25 = **R46.25**, which is 2.3% of
the account and outside the plan's band entirely.

If the broker offers 0.001 nano lots, which is 100 units, round **down** to 400
units.

6. **Realised risk.** 400 x 0.00185 x 25 = **R18.50**, against an intended
   R20.00. Inside the band, below the target, which is the correct direction to
   miss in. This is the figure the checklist and the journal read, not the
   R20.00.
7. **Notional, in rand.** Face value is 400 x 1.0850 = 434.00 **USD**, which is
   not a rand figure and cannot be shown as one. Carry it back through the same
   leg as the risk: 434.00 x 18.50 = **R8,029.00**, about 4.0 times the account
   balance. That is the leverage number.
8. **Reward to risk.** (1.0925 - 1.0850) / (1.0850 - 1.0825) = 0.0075 / 0.0025 =
   **3.0R**. Clears the 2.5R minimum required at LOW conviction.

### Example B: USDJPY short, 2% risk

Setup: price rejected the upper channel line on the 4h with a bearish engulfing
bar. Entry 155.00, stop 155.30, just beyond the channel. Target 154.10 at the
lower channel line.

1. **Risk amount.** R2,000 x 0.02 = **R40.00**
2. **Stop distance.** (155.30 - 155.00) / 0.01 = **30.0 pips**. Note the pip
   size: JPY pairs are quoted to two decimals, so a pip is 0.01, not 0.0001.
3. **Pip value per unit.** This is the conversion leg, shown explicitly. One pip
   on one unit is 0.01 JPY. Rand per yen is not quoted directly, so derive it:

   ```
   JPY to ZAR = USDZAR / USDJPY = 18.50 / 155.00 = 0.119355 rand per yen
   ```

   Then: 0.01 x 0.119355 = **R0.00119355 per pip per unit**
4. **Units.** 40.00 / (30.0 x 0.00119355) = 40.00 / 0.0358065 = **1,117.1 units**
5. **Lots.** 1,117.1 / 100,000 = **0.0112 lots**

At a 0.01 lot minimum, round down to 1,000 units. **This trade is tradeable at
a standard micro-lot broker and the EURUSD trade above was not.**

6. **Realised risk.** 1,000 x 0.00119355 x 30 = **R35.81**, which is 1.79% of
   the account. Inside the band, against an intended R40.00.

   That percentage is `PositionSize.realised_risk_fraction`. The plan states
   the rule in both forms in one line, "1% - 2% of the account balance (R20 -
   R40)", and the engine held only one of each pair: the money realised and
   the fraction intended. The share is the missing cell, and the engine now
   holds it rather than leaving a report to divide two money fields at render
   time. The checklist in section 8 is still ticked in money, which is the
   other half of the same sentence in the plan.

   That gap is about 10.5%, and it is the reason `realised_risk_amount` exists as its
   own field. Journal this trade against R40.00 and a R71.61 win reads as
   +1.79R when it was actually +2.00R. Every R-multiple in the file would be
   wrong by the same ratio, and those R-multiples are the only evidence the
   conviction model is ever judged on.

7. **Notional, in rand.** 1,000 x 155.00 = 155,000 **JPY**. Through the same
   conversion leg: 155,000 x 0.119355 = **R18,500.00**, or 9.25 times the
   account balance. Leaving this in yen would have printed "155,000" on a ticket
   whose money fields are all supposed to be rand.
8. **Reward to risk.** (155.00 - 154.10) / (155.30 - 155.00) = 0.90 / 0.30 =
   **3.0R**.

At a 0.001 nano-lot minimum, round down to 1,100 units instead: realised risk
1,100 x 0.00119355 x 30 = **R39.39**, notional R20,350.00.

### Why the two examples differ

A yen pip is worth less per unit than a dollar pip, about R0.0012 against
R0.0019 here. Less value per pip means more units for the same rand risk, and
more units clears a broker minimum that fewer units does not.

The practical consequence on this account: **JPY-quoted pairs size larger and
are the ones most likely to be tradeable.** That is a mechanical fact about
quoting conventions, not a view on the yen, and it should not be mistaken for a
reason to prefer those pairs on merit.

### Rounding is always down

Never nearest, never up. On a R2,000 account the gap between one micro lot and
two is a doubling of risk, not a rounding error. Rounding down costs a few cents
of expected profit and keeps the rule intact.

---

## 3. Conviction to size ladder

Conviction modulates size. It does not gate entry, except at NONE.

| Conviction | Position in band | Risk fraction | On R2,000 | Minimum reward to risk |
|---|---|---|---|---|
| HIGH | top | 2.0% | R40.00 | 1.5R |
| MEDIUM | midpoint | 1.5% | R30.00 | 2.0R |
| LOW | bottom | 1.0% | R20.00 | 2.5R |
| NONE | no trade | no trade | R0 | no trade |

The risk fractions are **derived, not fixed.** Each level holds a position in
the band, and the band's ends are `risk_per_trade_min` and `risk_per_trade_max`
in config. With the plan's 1% and 2% that produces the column above.

This matters when you change the band. If a review sends you to lower
`risk_per_trade_max` to 1.5%, the whole ladder moves down with it: HIGH becomes
1.5%, MEDIUM 1.25%, LOW stays 1%. A hardcoded ladder would keep asking for 2%,
`position_size` would clamp it and attach a warning, and the checklist below
would then read that warning as a refusal. Every high-conviction setup would be
rejected because two numbers disagreed.

Three things about this table.

**Size rises with conviction, and the reward requirement falls.** They run in
opposite directions on purpose, and the reason is an assumption rather than a
finding: that hit rate rises with conviction, so a strong case can pay off at a
nearer target while a thin one has to pay more on the occasions it works.

**That assumption is untested.** It is exactly what `evaluate` measures, and by
that function's own standard it needs roughly 30 closed trades per bucket before
anyone should believe it. Confirmation looks like `hit_rate` rising from LOW
through MEDIUM to HIGH. Refutation looks like hit rate flat or inverted across
buckets, and if that is what the journal shows, the reward ladder has no basis
and should collapse to one minimum applied to every trade. The numbers above are
a starting position chosen because it is the conservative one: if the assumption
is wrong, demanding more reward on the trades the model is least sure of costs
missed trades rather than lost money.

**LOW conviction is still a trade.** Refusing everything below HIGH sounds
disciplined and is not: it would leave the account idle for weeks and push you
toward taking marginal setups out of boredom, which is the overtrading the plan
warns about. A LOW conviction pair with a clean channel touch is a 1% trade.

NONE means the engine has no view. There is no bias layer to add to the chart,
so there is no trade this system is entitled to an opinion on.

---

## 4. Limits, and what each one is for

`check_limits` reports one outcome per limit, not a yes or no, because each limit
means something different about what to do next.

| Limit | Default | What it is actually protecting |
|---|---|---|
| `max_concurrent_positions` | 3 | Attention, not capital. The plan runs on 1h and 4h charts managed by hand. A fourth open ticket is where management degrades and stops get moved. |
| `max_correlated_exposure` | 4% per currency | Long EURUSD and long GBPUSD is one short-USD bet wearing two tickets. Both lose together on any dollar rally. Counting them as two independent 1% trades understates the real exposure by half. |
| `max_daily_loss` | 4% (R80) | Revenge trading, given a number. When it bites, the session is over. Realised losses only: an open trade sitting underwater is not yet evidence of anything. |
| `max_drawdown_pause` | 10% (R200 from peak) | The model, not the trader. A drawdown this deep on a fundamental bias engine more likely means the weights are wrong than that variance was unkind. Stop and review before resizing. |

On correlated exposure, the full risk of a position is attributed to **both** of
its legs, not split between them. A pair trade genuinely does stake the whole
amount on each leg's behaviour. This is conservative and it will occasionally
overstate a genuinely hedged book. On a R2,000 account that is the right error
to make.

### Three outcomes per limit, because two is not enough

Each limit comes back **clear**, **breached** or **not performed**.

Not performed means an input the limit needs was not supplied, so nothing was
compared. It is not a pass. `check_limits` used to return an empty list of
refusals in that case, which read as every limit cleared, and the only caller
that could have produced one supplied no open positions, no daily profit and
loss and no equity peak. An empty answer from a check with nothing to check
against is the shape of defect `docs/decisions/0002-representing-not-known.md`
exists to stop.

What each outcome does to the ticket:

* **Clear.** The limit was compared and there is room. The detail line carries
  the measured figure and the ceiling, so the number can be read rather than
  trusted.
* **Breached.** The limit was compared and there is not. It prints on the ticket
  with the figure, and for correlated exposure with the currency named, because
  "too much exposure" does not tell you which ticket to drop. A breach exits 3,
  ruled on issue #46: exit 3 is a guard rule refusing rather than an error, and
  `--force` covers the two attention limits and not the two that protect
  capital. Nothing reaches that exit code yet, because no command calls
  `check_limits`.
* **Not performed.** Printed as not performed, never as clear. It does not block
  the ticket: two of these four limits have no automated source at all today, so
  refusing on absence would refuse every trade, and a gate that refuses
  everything is a gate that gets switched off along with the checks that were
  working. It does mean the run is not all clear, and it is your cue to check
  that one limit by hand in the terminal before the box in section 8 is ticked.

### What is automated today, stated plainly

**All four limits are checked by hand.** Not one of them is performed on a live
sizing run, and the reason is the same for all four: every input they need
describes the book right now, and nothing in this repository can see the book
right now.

**The journal is a record of completed days.** Trades are not written into it by
hand at entry. They arrive from the broker as an email statement, once a day,
with a weekly one behind it, which the owner stated on issue #46. So the file is
complete up to the last statement and blind to today. A position opened this
morning is not in it, and a position opened and closed today never appears as
open at all. Counting its open records would produce a number, and a number
reads as knowledge, which is worse than the silence it replaced.

That is why the count is not the concurrent limit's input:

| Limit | The input it needs | On a live run |
|---|---|---|
| Concurrent positions | the open book right now | not performed |
| Correlated exposure | the open book right now | not performed |
| Daily loss | profit and loss closed today | not performed |
| Drawdown pause | an equity peak | not performed |

The configured names and numbers are in the table at the top of this section and
are not repeated here.

The distinction that survives, and it is the one ADR 0002 rule 1 names: a figure
of `0.0` for a day the journal covers is a **reading**, the day was flat. The
absence of any figure for today is `None`, and `None` is what a live run has.
`check_limits` answers the first with a performed check and the second with not
performed, and `tests/test_limit_checks.py` pins both so they cannot collapse
back into one argument.

The equity peak has no source at all, on any day. `TradeRecord` holds
`account_balance_at_entry`, which is a balance at an entry time, not a peak, and
is wrong across a withdrawal. Deriving one from it would produce a plausible
wrong drawdown, so the drawdown pause is checked by hand and this document does
not pretend otherwise. When a balance history exists the limit turns on with no
further decision.

**What the ticket prints instead.** The journal path, how many open records the
file holds, and when that file was last written. The last of those is a fact
about the file and not a coverage date: a file written this morning may hold a
statement covering the day before yesterday. If the journal cannot be read or a
line will not parse, the open book is **not known**, which is different from
empty and different again from a file that does not exist yet.

**What would turn these limits on.** Something that reads the broker's daily
statement into the journal, at which point the two position limits and the daily
loss become performed for the days it covers. It is not built, it is not asked
for here, and until it exists no part of this document claims any limit is
automated.

---

## 5. Blackout policy

The plan says avoid trading during high-impact news. The guard makes it
checkable.

**Window: 30 minutes before a release, 60 minutes after.**

The asymmetry is deliberate. Thirty minutes before covers the pre-positioning
drift and the liquidity thinning. Sixty minutes after is longer because **the
first move is frequently wrong.** Price spikes on the headline, then reverses as
the detail is read, the revisions are noticed and the algorithmic flow unwinds.
Entering on the spike means entering at the worst price of the hour, in the
direction about to fail. Standing aside through the reversal, not just through
the release, is the whole point.

**Either leg blocks the pair.** A EUR event blocks EURUSD regardless of what the
dollar is doing. The euro is half the price. Checking only the quote currency is
the easy mistake, because the quote currency is where the pips are, and it would
leave every EUR, GBP, AUD and NZD release unguarded on exactly the dollar pairs
the plan trades most.

**The ten categories from the plan** are encoded in `HIGH_IMPACT_KEYWORDS` and
matched against event titles, on top of whatever impact rating the feed
publishes: NFP, interest rate decisions, GDP, CPI and PPI, retail sales, UK and
Canada employment, trade balance, central bank speeches and press conferences,
FOMC minutes and ECB accounts, geopolitical events and summits. The key both
maps file that sixth class under is `employment_other`, which is the
classifier's existing spelling and what the join needs; the plan's own wording
is the one above. Feeds mislabel. An
unscheduled ECB remark tagged medium impact still moves a pair forty pips. The
keyword match catches those.

**Geopolitical events are named, not enforced.** The feed publishes summits and
similar events under "All", which the calendar source records as `GLOBAL`, and
`GLOBAL` is neither leg of any pair, so the leg check cannot match one. A global
event never blocks a pair. It is named on every pair as `event:global`, and
whether to stand aside for it is the owner's judgement. Item 10 stays a human
judgement. The feed covers scheduled political events too thinly to enforce the
plan's tenth category, so `calendar_guard.global_events` names the event, for
example "GLOBAL BRICS Summit at 2026-09-13 10:15 SAST", and the report and the
dashboard show it rather than standing aside for it. Because it is true of every
pair, the dashboard prints it once as a run condition with the event named
(#227).

**Which rating counts is one decision in one place.** `BLACKOUT_IMPACTS` holds
it, `DEFAULT_MIN_IMPACT` is derived from it so the source returns what the
guard blocks, and `is_high_impact` reads it rather than naming a level of its
own. Until #228 it named one, so widening the policy to `Medium` would have had
the source returning medium rows and the report tagging them while the guard
blocked none of them.

**Two maps, and they answer different questions.** `HIGH_IMPACT_KEYWORDS`
decides whether to stop trading. `calendar.AVOID_PATTERNS` decides what to call
an event on the report. They carry the same ten class names, so a report can
join a blackout to a class, but a title can land under different keys in each:
"Unemployment Rate" is filed under `nfp` by the guard, whose keys carry the
wording of the US release that publishes the rate inside payrolls, and under
`employment_other` by the classifier, which reads it by subject. On a British
print the guard's key is the wrong label on a correct block. Join on the event,
not on the key.

**A tagged row is not always a blocked row, and one case is deliberate.** US
initial jobless claims, which the feed sends as "Unemployment Claims", prints
weekly every Thursday. Blocking it would open a blackout on all seven dollar
pairs one day in five, permanently, and the plan's employment item is the
monthly payrolls print. So the row is tagged as employment and the guard does
not call the morning untradeable, which a report showing the class can carry.
No renderer shows that class yet. The engine names it, the owner judges it.
Ruled on #228.

**That ruling depends on the policy above.** The feed rates this release
Medium, so widening `BLACKOUT_IMPACTS` to include Medium blocks it on the
rating and brings back the weekly blackout the ruling rejected. A test pins
that consequence, so widening the policy fails it rather than surprising
someone on a Thursday. Every other row of the committed capture the
two maps read differently is pinned in `tests/test_blackout_windows.py` with
its reason, so a wording change in either map fails a test rather than opening
a quiet gap.

**Clear and unknown are different answers, and only one of them is clear.**
`is_blacked_out` can return three things: blocked, clear, or unknown. Unknown
means the calendar it was given does not reach the moment being checked at
all, most often because a fetch failed or a cached week does not extend to
today, and it is not a quieter version of clear. Before this distinction
existed, both cases returned the same value, `(False, None)`, so a broken
scrape and a genuinely quiet morning were indistinguishable on the page. The
pre-trade checklist below only lets the news box be ticked on a real clear
answer; on unknown, it says to check the calendar by hand and to write down
that the guard could not.

### What unknown coverage does to a trade

The fail direction is not one direction. The owner ruled on #24 that it splits
by event category, and the reason is that the two categories differ in how much
a miss costs:

* **Central bank rate decision: fail closed.** Unknown coverage over a rate
  decision makes the pair not tradeable. A rate decision is the release the
  heaviest pillar in the model is directly about, and being long into an
  unexpected one is the kind of loss the calendar exists to prevent.
* **Statistical release: fail open, with the marker visible.** The pair stays
  tradeable, carries `event:unknown` with the reason, and the trader reviews
  the calendar themselves as the daily routine already asks. Refusing all 28
  pairs on one failed fetch costs a full trading day over an outage that may
  clear on the next run, and the routine's own calendar review is the backstop.

#### The interim rule, and exactly how much of it is missing

Be precise about what is absent, because a broad reading of "not evaluated"
is as wrong as a broad reading of "fail closed".

**What does work today.** `HIGH_IMPACT_KEYWORDS` carries a `rate_decision`
category, so a rate decision the feed publishes inside the fetched week is
matched by `is_high_impact`, produces an `event` blocker, and makes the pair
not tradeable. That is fail-closed behaviour on a rate decision, in the code,
now.

**What is missing is two narrower things.** The scheduled-meeting calendars for
the eight central banks, which are the only source that reaches past the weekly
feed's horizon, and the rule that fails closed on **unknown coverage** over a
rate decision rather than on a rate decision the guard could see. Neither
exists, and the second cannot be built without the first: with nothing that
reaches beyond a week, a literal "fail closed when coverage might hide a rate
decision" blocks every pair on every run, because the engine can never confirm
that no rate decision is due. It would take the account from trading to not
trading on the day it shipped.

**So the interim rule is: the fail-closed half applies to rate decisions the
feed shows, and the gap past the feed's horizon is not marked.** This is the
part a reader has to carry themselves, and it is written here rather than left
to fall out of the code.

**The gap is unmarked, and that is a real cost rather than a formality.**
`event:unknown` is the only unknown marker the engine emits, it comes from the
statistical guard, and it fires when that guard could not answer. It says
nothing about a rate decision eight days out that the weekly feed was never
going to show. A Tuesday run whose fetch succeeded, whose week is quiet, and
whose FOMC is next Wednesday prints an unqualified `yes` with no marker at all.
The daily routine's own calendar review is the whole of the backstop for that,
and it is the reason the routine keeps it.

What this must never become is the opposite error, reading "the feed showed no
rate decision this week" as "no rate decision is due". Silence and an all-clear
do not look the same, which is ADR 0002 rule 4, and today only the trader can
tell them apart on this one question.

The fail-closed half on unknown coverage lands when there is a calendar to fail
closed against. It is the planning desk's to decompose, per the owner's ruling.

**The same direction governs the conviction cap.** A run that blocked a pair on
an outage while still awarding it HIGH conviction would be incoherent, and so
would the mirror image: a horizon the guard could not see caps conviction at
LOW exactly where a release it *did* see caps it. An unseen calendar is never
worth more than a seen one. `docs/scoring-spec.md` section 5.4 carries the row.

**That cap is silent, and a reader should know it.** The horizon answer reaches
`conviction_for` and is then discarded, so a pair demoted because the guard
could not see the next 24 hours looks identical to one demoted because it found
a release, and to one that graded LOW on its own spread. Nothing on `PairBias`
records which. That is ADR 0002 rule 3 unsatisfied for this one input, and it
predates the third answer: the cap on a release the guard *did* find has always
been silent the same way. Making it visible means a field the reports render,
which is a change to `PairBias` and therefore to `src/fbe/types.py`, so it is
named here as a gap rather than taken. It costs nothing today because no
horizon guard is wired in yet, and it costs a confusing tier the day one is.

**The journal records which of four things happened.** `TradeRecord.blackout_check`
holds `clear`, `unknown`, `not_run` or `inside_window`, and `fbe journal add` sets
it from the cached calendar at the recorded entry time (#336). `unknown` on a
record means the trade was entered while the guard was blind, including an entry
older than the cached week, which the feed no longer holds. `inside_window`
means the entry was inside a release window on one of the pair's legs: the
command names the release and when the window reopened, and records the trade
rather than refusing it, because the journal says what happened. A correction
keeps the answer recorded at entry. That is the count proposal #2 asks for:
if the override is most of the runs on which the state fired, the guard has been
converted into a prompt and this policy needs revisiting. A boolean could not
produce that count, which is why it was replaced.

### Holding through an event is a different decision

Entering into a window and holding through one are not the same choice, and the
guard treats them separately.

Declining an entry is free. The setup either survives the window or it does not,
and skipping it costs a missed trade.

Exiting is not free. Closing to dodge a release pays the spread twice, abandons
a stop placed on structure, and gives up the trade's remaining expectancy on the
strength of an event that might not touch it. A rule that flattens everything
before every high-impact print bleeds the account through costs alone.

The distinction is buffer, measured against `TIGHTEN_BUFFER_R`, which is
**1.0R**. Inside a window there are two branches and no gap between them:

* **At or above 1.0R: TIGHTEN.** The position can absorb a full stop-distance
  move against it and still be at breakeven, which is the size of adverse move a
  high-impact release routinely produces. Manage it with the plan's own tools.
  Take partial profit at the nearest support or resistance, or pull the trailing
  stop in.
* **Below 1.0R: FLATTEN.** This includes a position in modest profit, not only
  one at or below breakeven. Up 0.5R with a rate decision ten minutes out is
  less than half a stop of cover, and a spike through a structural stop is
  precisely the loss the news rule exists to prevent. Close it and re-enter
  after the window if the setup survives.

When the calendar cannot be read, a position already on is not told to hold.
`action_for_open_position` runs the same coverage check as an entry first, so a
failed fetch or a cache that ends before the moment answers unknown with the
reason, and HOLD means the calendar was read and is clear (#199). The same check
runs first in `next_clear_time`, which turns a blocked pair into the time it is
next clear, and it answers unknown rather than a time when the data cannot
vouch for the end of the window.

The comparison is inclusive: exactly 1.0R tightens. Open profit is measured in R
against `realised_risk_amount`, the same denominator the journal uses, so the
number on the screen and the number in the file mean the same thing. 1.0R is a
threshold, not a measurement. Revisit it with `journal.evaluate_by_guard_action`,
which groups closed trades by `guard_action`: positions held through a window,
tightened for one or flattened for one, against the trades no guard saw. The
measurement is the comparison between those groups, not a count of flattens.

This connects to the plan's time-based exit. A trade that has stalled and is
drifting toward a scheduled release is not waiting for its thesis, it is waiting
for a coin flip. The stall and the approaching event are the same signal.

---

## 6. Journal

Storage is `data/journal/trades.jsonl`, one JSON object per line, append-only.

JSONL rather than a spreadsheet because a crash damages one line instead of the
file, there is no cell to fat-finger and no formula to break, it diffs and
versions cleanly, and it holds the nested bias snapshot natively. A record
cannot be quietly edited after a bad week, which matters when the file is
evidence about your own discipline. Export to CSV when you want to look at it.
That is a viewing format, not a storage format.

Corrections are appended with the same `trade_id`. Readers keep the last line
per id and the superseded line stays in the file.

### One breaking change to records already on disk

`blackout_checked`, a boolean, was replaced by `blackout_check`, which holds
`clear`, `unknown` or `not_run`. `load` refuses a line carrying a field
`TradeRecord` does not have, and it refuses the file rather than the line, by
design: dropping a line understates the trade count and flatters every figure
computed from it. **So one record written before this change makes the whole
journal unreadable.**

The fix is a one-time rewrite of the file, replacing `"blackout_checked": true`
with `"blackout_check": "clear"` and `"blackout_checked": false` with
`"blackout_check": "not_run"`. Those are the honest translations: the old `true`
meant the guard was consulted and said nothing was wrong, and the old `false`
covered both "no guard ran" and "the guard could not see", which is the collapse
the new field exists to undo. Records written under the old field cannot say
which, so they take the state that claims least.

No shim, and no silent acceptance of the old name. A reader that quietly mapped
the old boolean would be inventing the distinction the field was added to
record. This is stated here because the journal is the one file in this
repository that is untracked, unbacked by anything automatic, and impossible to
reconstruct, and because nothing in `src/` writes it yet, so the set of affected
files may well be empty. It is worth a look before the first run after this
lands rather than a surprise on the run after that.

### What each record holds

**Execution:** `trade_id`, `pair`, `direction`, `opened_at`, `closed_at`,
`entry`, `exit_price`, `stop`, `target`, `units`, `lots`, `broker`.

**Risk:** `risk_amount` and `risk_fraction` in the account currency, populated
from `PositionSize.realised_risk_amount` and never from the intended
`risk_amount`, plus `account_balance_at_entry` and `account_currency`.

Both are absent, as `None`, when the position cannot be valued in the account
currency at all. `fbe.risk.pip_value` reaches the account currency from the
pair's quote currency or it raises, and nothing in this repository supplies a
rate into ZAR: no G10 cross carries a ZAR leg, `fbe.datasources.prices` has no
USDZAR series, and `data/manual` holds none either. So on the owner's own
account every record written today carries an absent risk and an absent
outcome, and that is the honest reading of it rather than a bug in the command.

A zero would be worse than the gap. The revenge rule below compares one trade's
`risk_amount` against another's, and a book of zeros ranks every unpriced trade
as the smallest position ever taken, reporting the escalation backwards while
looking complete. `docs/decisions/0002-representing-not-known.md` is the general
form of this. Closing the gap means a ZAR rate source, which is data work and
not a change to the journal.

**Discipline flags read this.** `journal.discipline_flags` skips the size half
of its revenge comparison when either record's `risk_amount` is absent, and
again when the two records carry different account currencies, rather than
treating an unpriced trade as a small one or comparing ZAR against USD. The
rest of the rule still fires and the flag simply says nothing about size.

It still finds the loss, which matters because on this account no record holds
a money figure at all. `r_multiple` is read first and `outcome_zar` next, and
when both are absent the rule reads the exit price against the entry, carrying
the direction: a long that exited below its entry lost, a short that exited
above it lost. That says whether the trade lost and nothing about how much, and
it needs no rate. Without it the rule would find no loss anywhere in the owner's
own journal and return an empty sequence, which this document and the function's
own docstring both tell the reader means a clean run.

`discipline_flags` reads two overtrading limits and keeps them as separate
flags, distinguished today only by the text of `detail`, since `DisciplineFlag`
carries three kinds and both of these are `overtrading`.
`OVERTRADING_TRADES_PER_WEEK` is a habit, counted over any rolling seven-day
window rather than a calendar week, because three trades late on a Sunday and
three early the following Tuesday are six inside six days and a calendar
reading calls both weeks clean. Where several breaching windows overlap, the
flag reports the densest of them, which is the number worth acting on.
`max_concurrent_positions` in section 4 is the limit the pre-trade checks exist
to refuse, so a journal holding a breach of it means the refusal was bypassed or
never asked for. Note that `_concurrent_check` reports not performed on every
run today, because it is never given an open book to count, so nothing has in
fact refused one of these yet.

The function takes a `RiskConfig` and defaults to `RiskConfig()`, which is the
packaged limit of three rather than whatever is in your own `fbe.yaml`. A caller
that has loaded a config should pass `load_config().risk`. Nothing in
`TradeRecord` records the limit that was in force when the trade was entered, so
reading an old journal against the limit of its day means knowing what that was:
`config_digest` pins the config but does not spell it out.

**Outcome:** `outcome_zar` net of costs, and `r_multiple`, which is
`outcome_zar` divided by the realised risk. Both are `None` while the trade is
open, and both are `None` when the risk is, for the reason above. `fbe journal
add` computes the outcome gross today: `BrokerConfig.commission_per_lot` and
`typical_spread_pips` exist and nothing reads them yet, so the figure the
command writes is the price move alone. R multiples are the only comparable
measure across different sizes and balances. A +2R on R2,000 and a +2R on
R20,000 are the same trade well executed. Divide by the intended risk instead
and every R-multiple in the file reads high by the rounding ratio, which
flatters the model rather than the trader and is invisible in the output.

**Technicals:** `setup` (`channel_bounce`, `trendline_break_retest`,
`double_bottom_neckline`), `timeframe` (`1h` or `4h`), and `exit_reason`, which
is one of the plan's six exits: `target`, `stop`, `trailing_stop`, `partial`,
`structure_break`, `time_exit`. Grouping by `exit_reason` is how you find out
whether the time-based exit saves money or cuts winners short.

Beside it, `guard_action` records the last instruction the calendar guard gave
about the position while it was open: `hold`, `tighten` or `flatten`, or empty
when no guard was consulted. Empty never means the guard said hold. It is a
separate field rather than a seventh exit, because a position flattened for a
release still ends through one of the six mechanics; the release is the
circumstance, not the exit. `journal.evaluate_by_guard_action` groups on it, and
that comparison is how `TIGHTEN_BUFFER_R` gets calibrated.

**The bias snapshot, which is the part that cannot be reconstructed later:**
`base_score`, `quote_score`, `spread_score`, `conviction`, `base_pillars` and
`quote_pillars` (all seven pillar scores for each leg), and `config_digest`.

Reconstructing that after the fact is impossible. Macro series get revised, the
cross-sectional normalisation depends on the whole universe on that day, and the
weights may have changed since. A snapshot at entry is the only version that is
true. Without it there is no way to ever answer whether the model said anything
useful, and the weights stay wherever they were first guessed, forever.

**Discipline:** `agreed_with_bias` and `blackout_check`, which is one of
`clear`, `unknown` or `not_run` rather than a yes or no. `unknown` is a trade
entered while the calendar guard was blind, and counting those against the runs
where the state fired is how the fail-open policy in section 5 gets checked
rather than assumed.

### Weekly review routine

Run this once a week, at the same time, away from the market.

1. Load the last two weeks of records, not one. Both time rules read across
   the edges of whatever they are given and neither can tell it was handed a
   slice: a loss that closed on Monday morning is invisible to a book loaded
   from Monday, and seven days of records fed to a rolling seven-day count is
   the calendar week the rolling window exists to avoid. Report on the week,
   load more than it.
2. Run `evaluate`. Read expectancy by conviction bucket. **Expectancy should
   rise from LOW through MEDIUM to HIGH.** If it does not, the conviction model
   is wrong, and the ladder is actively harmful because it is putting more money
   on the worse trades. The response is to re-weight the pillars or flatten the
   ladder until the model earns the difference back. Flatten it by lowering
   `risk_per_trade_max` toward `risk_per_trade_min` in config, not by editing
   the ladder itself, so every rung moves together and nothing ends up clamped.
   Read `hit_rate` while you are there: it is the evidence for or against the
   reward-to-risk ladder in section 3.
3. Check sample size before believing any of it. At five trades a week, thirty
   closed trades per bucket is roughly where a difference in expectancy becomes
   worth acting on. Below that the report is a record, not evidence. Reading it
   as evidence is how a working model gets tuned into a broken one.

   You do not have to remember the number. Every bucket carries
   `below_evidence_threshold`, true while it holds fewer closed trades than
   `journal.EVIDENCE_THRESHOLD_TRADES`, and it carries its own `trades` count
   beside every figure. It is a flag rather than a sentence so that anything
   rendering these numbers has to decide what to do about it.

   Each `hit_rate` also arrives with `hit_rate_low` and `hit_rate_high`, the
   ends of a 95% interval computed from the bucket's own record. Read those
   before reading the difference between two buckets: three winners from four
   trades is a hit rate of 75% with an interval running from 30% to 95%, which
   cannot tell a good bucket from a bad one. Two buckets whose intervals overlap
   have not yet been told apart, whatever their point estimates say, and that is
   a real answer rather than a missing one.
4. Run `discipline_flags`. Read every revenge, overtrading and against-bias flag
   without arguing with it.
5. Group by `exit_reason`. Which exit is making money and which is leaking it.
6. Group by `setup`. Which technical patterns actually work for you.
7. Count the overrides, the trades where `agreed_with_bias` is false. If they
   consistently beat the model, the model is the problem. If they consistently
   lose, the discipline is.
8. Write the conclusion into the `notes` of the trades it applies to.

---

## 7. The account size constraint, stated honestly

At R2,000 with R20 at risk and a channel stop 25 pips wide, several G10 crosses
size below any retail broker's minimum lot. Example A above is one of them.

This is not a defect to engineer around. It is arithmetic. The available
responses are:

1. **Trade fewer pairs.** Concentrate on the pairs that do size cleanly at this
   balance, which on a micro-lot account skews toward JPY-quoted pairs and the
   tighter-spread majors.
2. **Wait for setups with tighter stops.** A stop 15 pips beyond a 1h trendline
   sizes larger than one 40 pips beyond a 4h channel. This must not become an
   excuse to place stops closer than structure justifies.
3. **Confirm whether your broker offers 0.001 nano lots.** That single fact
   changes which pairs are tradeable more than anything else in this document.
4. **Grow the account.** The constraint dissolves on its own above roughly
   R10,000.

The response that is not available is taking the minimum lot anyway. That
silently converts a 1% trade into a 2-4% trade, and at that point the plan has
stopped being a plan.

**Broker values must be confirmed.** The broker profile lives in the config as
its own section, `broker`, and carries `name`, `min_lot`, `lot_step`,
`contract_size`, `typical_spread_pips`, `commission_per_lot` and `confirmed`.
Its defaults are typical retail figures, not a quote from any specific broker,
and `confirmed` defaults to `false`. Read `min_lot`, `lot_step` and
`contract_size` off your broker's contract specification, place one minimum-size
trade to confirm the fill, then set the values in your config and set
`confirmed: true`. Sample the spreads from your own terminal during the hours
you actually trade.

Until you do, the profile is unconfirmed, and that fact is legible in three
places rather than assumed away. `fbe doctor` reports the profile as unconfirmed
and prints the three lot values it is using, and `fbe doctor --strict` exits 1
on it. Every ticket `fbe size` produces from an unconfirmed profile carries a
`broker:unconfirmed` warning naming those values. Nothing refuses to run: the
defaults are usable and a size is still produced. The point is that a ticket
sized on numbers nobody has checked never reads the same as one sized on
confirmed numbers, which is the rule in
`docs/decisions/0002-representing-not-known.md`. The confirmation state is not
part of the config digest, so setting `confirmed: true` does not make the run
across that date read as not comparable in `--compare`: a broker profile
changes what can be sized, not what anything scores.

---

## 8. Pre-trade checklist

Run this before every ticket. It takes about two minutes.

**Bias, from the engine**

- [ ] Pair is on today's shortlist with a direction and a conviction.
- [ ] Conviction is not NONE.
- [ ] `tradeable` is true, and any strings in `blockers` are `:unchecked` or
      `:unknown` markers only, not a real block. Read every one of them: a
      tradeable pair can still carry `event:unknown`, and that is exactly the
      case the News section below exists to catch.
- [ ] Spread score is meaningful, not a rounding difference between two flat
      currencies.

**News**

- [ ] `is_blacked_out` returns clear, `(False, None)`, for the pair, right now.
      This box may only be ticked on that exact answer.
- [ ] If `is_blacked_out` returns unknown, `(None, reason)`, this box stays
      unticked regardless of anything else on the page. Unknown means the
      guard tried to check and could not, most often because the calendar
      fetch failed or the cached week does not reach today; it is not a
      quieter version of clear. Check the calendar by hand for **both** legs
      before doing anything else, and write in the journal that the guard
      could not check and why, using the reason it gave.
- [ ] No high-impact event on **either** leg within the next few hours that would
      catch the trade mid-flight.
- [ ] If something is scheduled, note `blackout_until` and decide now what
      happens to the position when it arrives.

**Technical, your own rules**

- [ ] Trendline or channel drawn from at least two significant swings.
- [ ] Price is **at** the line, not chasing it from halfway across the channel.
- [ ] Confirmation is present: engulfing bar, hammer, doji, or a retest of a
      broken line.
- [ ] The 4h agrees with the 1h. If they disagree, there is no trade.
- [ ] Your technical direction matches the engine's bias. If it does not, you can
      still take it, but mark `agreed_with_bias` false so it is counted
      separately.

**Levels**

- [ ] Stop is just beyond the opposite side of the channel or the key line.
      Structure decides the stop. The account does not.
- [ ] Target is at a real support or resistance level, not a round pip count.
- [ ] Reward to risk clears the minimum for this conviction: 1.5R HIGH, 2.0R
      MEDIUM, 2.5R LOW.

**Size**

- [ ] `position_size` run with the **current** USDZAR rate, not this morning's,
      and with whatever second leg the pair needs (`USDJPY` for a yen cross).
- [ ] `risk.refusing(warnings)` is empty. Read every string in `warnings`, the
      way the `blockers` box above asks: most of them describe the size that
      was produced rather than withholding it, and the two that withhold it
      also come back with `units` and `lots` at zero. If the size is below the
      broker minimum, the trade does not happen, and it is never rounded up to
      reach the minimum.
- [ ] The notes that are not refusals have been read rather than skipped.
      `size:shortfall` means the lot step cost more than a fifth of the
      intended risk, which is routine on this account and is why the box below
      is the one that decides. `spread:unchecked` means the profile lists no
      spread for this pair, so the tight-stop check did not run: that is a
      statement about what was checked, not about the trade.
      `broker:unconfirmed` is on every ticket until a profile is confirmed
      against a broker contract specification.
- [ ] **`realised_risk_amount`**, not `risk_amount`, is between R20 and R40.
      That is the money actually on the book after rounding down.
- [ ] `notional` reads as a rand figure and the leverage it implies is one you
      are willing to carry.

**Limits**

- [ ] Every limit on the ticket reads **clear**. A limit reading **not
      performed** is not a pass: check that one by hand against the broker
      terminal before ticking its box below. **Today that is all four, every
      time.** The journal is a record of completed days, so nothing in the
      engine can see the book you are about to add to. The four boxes below are
      yours, and the ticket's job is to say plainly that it did not check them.
- [ ] Fewer than 3 positions open. Count them in the terminal, not from the
      ticket. The ticket prints the journal path, how many open records the file
      holds and when the file was last written, which is the basis for a count
      of the days the statement covers and not of today.
- [ ] No currency leg exceeds 4% total exposure once this trade is added.
- [ ] Not down 4% or more on the day. The engine cannot see today's closes, so
      this is the broker's figure, not the journal's.
- [ ] Not in a 10% drawdown from peak. Nothing here records a balance history,
      so there is no automated version of this box and there is not going to be
      one until something does.

**Record**

- [ ] Journal entry written at entry, with the bias snapshot, before you walk
      away from the screen.
- [ ] Time-based exit decided now: how long does this trade get before a stall
      closes it.

If any box is unchecked, there is no trade. The best trades are often the ones
you did not take.
