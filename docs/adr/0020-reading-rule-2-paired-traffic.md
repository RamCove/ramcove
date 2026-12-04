# ADR 0020: Reading rule 2.0, paired traffic

Status: accepted, 2026-12-04. Selectable per profile version; rule 1.0 stays available.

## Context

Under reading rule 1.0 a challenger steps up a 3% grid from the champion's fixed score, one 8-minute run per
step on fresh traffic, and stops at the first run that fails. On the profile's H100 PCIe the outcome of a run
depends far more on the schedule it draws than on the engine:

- the same stock engine on four schedules at the same rate ranged from 90.6% to 98.5% of requests within the
  limits, so it passed some steps and failed lower ones;
- the same stock engine run twice on identical traffic gave the same pass or fail in 8 of 8 runs, with the
  share of requests within the limits within 0.7 points;
- a scheduling change that kept 97.0–100% of requests within the limits on that traffic (stock: 90.6–98.5%)
  beat stock on all 8 paired runs by 1.5–6.4 points, yet its rule 1.0 evaluation ended below the champion.

Almost all of the noise is which schedule a run draws, not the engine.

## Decision

A profile version selects its reading rule in a `reading` section. Without one it reads with rule 1.0, as every
earlier profile did; those profiles keep their exact JSON and rule hash.

Rule 2.0, paired traffic (`{"version": "2.0", "schedules": 3, "load_steps": 2}`):

- Each question-bank period has `schedules` paired traffic schedules, drawn from the bank's secret traffic
  seed. Every challenger in the period and the champion run the very same requests.
- The champion runs each schedule once at its fixed score. The worker keeps those runs with its calibration
  and reuses them for every evaluation in the period; a new period, a new champion or a new score measures
  them again.
- The challenger runs the same requests `load_steps` grid steps faster (two 3% steps: 6.09% more load): the
  schedule is drawn over a window 6.09% longer and played back 6.09% faster, so the requests, their order,
  their gaps and the bursts are the same, only closer together.
- The challenger holds a schedule if its share of requests within the latency limits is at least the
  champion's, nothing is left unfinished, the memory ceiling holds, and its errored, rejected or timed-out
  requests stay within the run's limit (or are no more than the champion's).
- It wins the reading only if it holds every schedule, and stops at the first one it does not. A win counts as
  a gain of exactly 6.09%; a loss is shown as below +6.1%.
- The winner checks follow as before. The tighter-budget memory evidence is judged the same way, on the same
  schedules at the champion's tighter-budget score.

The drift and burst-recovery checks of a single run are not part of the paired comparison: they are ratios
within one run, and on the busiest schedules they fail the champion and the challenger alike.

## Consequences

- A challenger's evaluation takes about as long as under rule 1.0 (screening, then at most three 8-minute runs,
  stopping at the first schedule lost). The first evaluation in each period also runs the champion's three
  schedules, about 30 minutes, and twice that for a winner's tighter-budget check.
- The comparison no longer depends on a lucky or unlucky schedule, so a genuine improvement shows up and an
  unchanged engine does not win by chance.
- Switching between rule 1.0 and 2.0 is a profile switch (profile versions 1.2.0 and 1.3.0 on the H100 PCIe).
  The engine, the workload and the latency limits are the same in both, so the champion's fixed scores carry
  over.
