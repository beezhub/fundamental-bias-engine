# 0019. A pair whose pillars disagree stays off the shortlist

Status: Accepted

## Context

Agreement is the share of pillar weight pointing the way the spread does. Below
`ScoringConfig.min_agreement` (0.60) it capped conviction at `LOW` and did
nothing else, so a contested pair could still reach the shortlist. On
2026-12-30 EURNZD did, at 58%, after a better supported pair was skipped for
sharing a currency with the first idea. Nothing on the card said it was weak.

The owner ruled on 2026-12-30 that the engine should make that judgement, and
that a very weak idea should not reach the shortlist.

## Decision

`bias.shortlist` drops a pair whose agreement is below `min_agreement`, before
the walk that keeps two ideas from sharing a currency. The report names each
pair dropped this way with its figure. Conviction and direction do not change,
so the pair still shows its lean in the table of 28.

The existing threshold is reused. A second number for the same idea would be
one more prior nobody can defend yet.

## Consequences

- The shortlist is shorter, and empty on some days.
- A shortlist from before this change is not comparable with one after it. The
  config digest does not move, because no setting changed.
- The threshold is a prior. Whether the floor improves results has not been
  measured.
