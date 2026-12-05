# How a submission is evaluated

This is the whole path a submission takes, in order, with the number that decides each step. It is the
same path the website shows on `/dashboard`; if the two ever disagree, the code in this repository is the
one that runs.

Every number below comes from the published profile (`config/profiles/…json`, served at `/v1/profile`)
and from the evaluator (`packages/evaluator/ramcove_evaluator/`). The values quoted are the ones in the
profile `ramcove-p1-h100pcie-qwen38-27b-fp8@1.2.0` that ships in this repository.

## The shape of it

```
  free checks ──►  queue place   ──► screening ──► capacity reading ──►    the rule    ──► question quality
   signature          free;            10 min        8-min runs from        ≤5% lose        4,000 questions
   manifest         books 2.41        200 bank       the champion's         ≥9% win         vs the champion
   patch scope       GPU-hours       questions       fixed score,         between: one      and a frozen
   duplicate                          memory          +3% per step        more reading        reference
       │                │                │                │                    │                   │
     no GPU         order fixed      fail: ends      stops at the first   lose: ends, no      fail: ends,
                   by admission                     run that fails       quality pass run    no win ──┐
                                                                                                       ▼
                                                                                              winner checks
                                                                                       band attainment, memory
                                                                                       evidence, short requests,
                                                                                       real conversations, soak
                                                                                          3.57 GPU-h, from the
                                                                                            published reserve
                                                                                                       │
                                                                                                       ▼
                                                                                                  promotion
                                                                                           in admission order;
                                                                                      champion code published;
                                                                         its winning score is final
```

## Why it is shaped like this

A capacity measurement is noisy, and every attempt spends the operator's GPU time, so the design has to
answer two questions at once: *is this change real?* and *is this measurement trustworthy?*

- **The champion is not measured against every challenger.** Measuring both sides for every submission
  would double the GPU bill and add the champion's noise to the challenger's. Instead a champion keeps the
  score it won with, measured in its own evaluation against the previous champion on the same GPU under
  the same rules, and every challenger is compared with that one published number. It is never measured
  again: another measurement of the same stack is only another noisy sample, and a score that moved after
  the crown would be impossible to follow. Only version 0, the tuned baseline, is measured on its own, once.
  Every worker runs the same frozen profile on the same GPU type, so a challenger measured later faces the
  same conditions.
- **Speed first, quality before any win.** A stack that serves more requests by answering them worse is not an
  improvement, so nothing wins without passing quality. But the quality pass is the longest step (4,000
  long-context questions, well over an hour; 1,000 and about 23 minutes from Profile 1.4.0), and a challenger whose reading does not clear the champion's
  score cannot win whatever its answers are. So the reading comes first, and the quality pass runs only for a
  challenger that clears the rule (ADR 0018). Screening's 200 questions still stop a broken stack before
  any capacity time is spent.
- **One evaluation decides.** There is no confirmation block and no rebase: a challenger is measured once
  against the fixed score, with a second reading only when the first lands in the undecided band.
- **The expensive checks are only for a winner.** Memory evidence, the short-request control, real
  conversations and the hour-long soak cost more than the evaluation itself. They run only after a winning
  reading, and they come from the published reserve, not from the submission's booking.

## Step by step

### 1. Free checks

Signature, manifest, patch scope, artifact limits, duplicate and lineage. No GPU is used, no registration
is needed and no queue place is taken.

### 2. Queue place — free

Submitting is free: the operator runs the evaluation workers and bears their GPU time. An admission books
**2.41 GPU-hours**: screening (0.17) plus one evaluation (2.24). That booking is what the queue cap is
counted against. **A winner's extra checks are not in it** — they come from the reserve — and neither is
the new champion's re-measurement.

Joining the queue needs a hotkey registered on the subnet; one active submission per hotkey and per
lineage. While the two-week queue is fully booked, a submission waits on the free waiting list and is
invited in order. The finalized block at admission and the order within that block fix the order in which
submissions are tested and promoted.

### 3. Screening — 10 minutes, 0.17 GPU-h

An isolated build, an engine start within 5 minutes, **200 questions** from this week's operator bank
(150 long-context, 50 general) sent as load, and the memory ceiling. Speed is not judged here. A
submission ends here on a build failure, a start failure, a ceiling breach, more than 5% of requests
errored or timed out, more than 5% of answers that break the output contract, or a smoke accuracy more
than 15 points below the champion's — and that last one only when the gap is also four standard errors
wide, because 200 items cannot separate a small difference.

### 4. Question quality — 4,000 questions, 1.00 GPU-h, only after a reading that clears the rule

The challenger answers the whole bank for this period: **3,200 long-context and 800 general** questions.
From Profile 1.4.0 the bank asks **800 long-context (200 per band) and 200 general** questions, about 23
minutes on the H100 PCIe instead of 90 (ADR 0021).
The long-context items are spread evenly over the four context bands — 800 each — because the rule bounds
accuracy per band, and the widest contexts would otherwise carry too few items to bound anything.
Its answers are compared, question by question, with the champion's answers to the *same* questions
(recorded once per worker per bank) and with a frozen reference implementation.

It must be no worse than the champion by more than 2.00 points overall (3.00 within any one stratum),
no worse than the frozen reference by more than 3.00 points, above the absolute floors (85% overall and
general, 80% per position group), and its answers must stay at least 90% as long as the reference's.
It runs after the capacity reading (section 5) and only when that reading clears the rule (section 6);
failing it ends the evaluation without a win. A challenger below the champion's score skips it.

The questions themselves come from the operator's bank, not from a validator: a seed derived with HMAC from
the operator's secret, the profile and the 7-day period. The bank's fingerprint is published a day before
its period starts and its seed is revealed once the period ends, so anybody can rebuild the exact
questions afterwards and check the grading.

### 5. Capacity reading — 8-minute runs, 0.36 GPU-h each

A reading starts at the champion's fixed score and steps up **3%** after every run that passes, up to 60%
above the fixed score. If the first run, at the fixed score, fails, one more run is made one step (3%)
below it: a pass there gives a measured score about 3% below the champion; a failure is recorded as
"below champion", with no rate. Each run is an 8-minute window of open-loop Poisson traffic with two one-minute
bursts, then up to 90 seconds of drain. A run passes when:

- at least **95%** of offered requests are qualified (every scheduled request counts, including those
  rejected, timed out or unfinished);
- at most **0.5%** errored, were rejected or timed out;
- p90 end-to-end time in the last quarter is at most **1.40×** the second quarter's — a queue that keeps
  growing means the rate is past capacity;
- after each of the two one-minute bursts, p90 end-to-end returns to **1.35×** the pre-burst level in the
  quiet stretch that follows. These two are ratios, so they apply only while that p90 is at least **half
  of the requests' own limits**: a stack with memory to spare is so fast before a burst that a harmless
  rise afterwards looks like a large ratio;
- every request answers within its stall limit (no gap over 2 s between output tokens) and comes back
  whole; a truncated answer does not qualify, however fast it was;
- nothing is still in flight when the drain ends;
- peak GPU memory stays under the ceiling.

The reading is the highest rate that passed, and it stops at the first rate that fails. A run is not
retried: one noisy run ends the reading where it is. Three runs is the expected length, which is why an
evaluation is budgeted at 2.24 GPU-hours rather than the 17 runs the grid allows.

### 5b. Reading rule 2.0 — paired traffic (profile versions that select it)

A profile version can replace the reading above with **paired traffic** (ADR 0020). Each question-bank period has
three secret traffic schedules. The champion runs each once at its fixed score; the worker keeps those runs for
the rest of the period. The challenger runs the very same requests **6.09% faster** (two 3% steps) and must keep
at least the champion's share of requests within the latency limits on **every** schedule, with nothing left
unfinished and no more errors or timeouts than a run allows. It stops at the first schedule it does not hold.
A win counts as a gain of exactly 6.09%; a loss is shown as below +6.1%. The tighter-budget memory evidence is
judged the same way. Run twice on identical traffic the same engine repeats its result within 0.7 points, while
the same engine on different schedules ranges over eight points: pairing removes that schedule luck.

### 6. The rule

Gain `G = reading ÷ the champion's fixed score − 1`, in integer parts per million.

| first reading | what happens |
| --- | --- |
| at or below **5%** | not a winner |
| at or above **9%** | winner; go to the winner checks |
| in between | exactly one more reading with fresh traffic; the average of the two must exceed 5% |

Because the comparison is arithmetic against a fixed number, a winner whose promotion is overtaken by a
newer champion can be re-compared without running anything again.

### 7. Winner checks — 3.57 GPU-h, from the reserve

Only a winning reading gets here. Each check answers a question the reading alone cannot:

- **Pooled band attainment (90%)** — the reading could pass overall while failing long contexts. This
  pools every passing run and checks each context band separately.
- **Accuracy under load** — the answers given while the load ran, pooled over the passing runs and the
  soak, against what the champion answered under load when its score was measured (its own winner checks;
  for the baseline, its three confirmation runs). An
  answer that never arrived counts as wrong, so dropping the hard questions does not help. The soak is
  what makes this sample large enough to bound: an eight-minute run is not.
- **Memory evidence** — the same reading again at a **25% smaller cache budget** (the profile's 40 GiB
  cache drops to 30; the simulator in this repository works on its own scale of 32 and 24),
  against the champion's fixed score at that budget, plus external accounting of resident idle
  conversations. A gain that disappears when the cache shrinks was not a memory gain. A reading that
  misses the margin gets one more before it fails, because one noisy run must not decide a winner.
- **Short-request control (P-ctl)** — one 10-minute run of short single-turn requests. A stack that wins
  on long conversations by making short ones worse is not an improvement.
- **Real conversations (P-live)** — one 20-minute run at 90% of the measured capacity where each turn is
  built from the model's *actual* previous answer. Slow systems cannot hide demand: every scheduled
  conversation counts from its arrival.
- **Soak** — one hour at 90% of the measured capacity. It is where leaks, fragmentation and slow drift
  show up; a reading is only eight minutes long and cannot see them.

Failing any of them means the submission is not promoted.

**Fast checks (Profile 1.4.0, ADR 0021).** The checks run cheapest first and stop at the first one that
fails: the context bands (from the reading's own runs, no GPU time), the memory evidence, question quality,
then short requests for **5 minutes**, real conversations for **10 minutes** and a **20-minute soak**, at the
same rates as above. Who wins does not change: a winner still passes every check, and a challenger that fails
one skips the rest. Earlier profile versions keep the order and lengths above.

### 8. Promotion

Promotions happen in
admission order, not in finishing order. When a champion is crowned, its patches are published (any miner
can fetch them with `ramcove-miner champion-code`) and **every worker measures the new champion's fixed
score again**: a search, three 20-minute confirmation runs, the tighter-budget score, the short-request
baseline and the champion's answers to the current bank — about 6.51 GPU-hours per worker, from the
reserve.

## What the dashboard shows while this runs

A worker reports where it is inside a stage, and `/dashboard` repeats it: `Screening: 100 of 200 smoke
questions answered`, `Capacity reading 1: run 2 at the champion's score +3.0%`, `Question quality: 2,300 of
4,000 answered`, `Winner check: 60-minute soak at 0.463 req/s`.

This is display only. It is written by the worker holding the lease, it is never an input to any decision,
and losing it changes nothing but the page. The vocabulary is in
`services/api/ramcove_api/services/queue.py` (`PROGRESS_STEPS`) and the wording in
`services/api/ramcove_api/services/public.py` (`progress_label`).

## GPU time, in one table

| Work | GPU-hours | Drawn from |
| --- | --- | --- |
| Screening | 0.17 | the submission's booking |
| One evaluation (reading, check; quality only after a reading that clears the rule) | 2.24 | the submission's booking |
| **Booked per admission** | **2.41** | the queue's two-week capacity |
| Winner checks | 3.57 | the reserve |
| A new champion | 0 | nothing is measured: it keeps its score and baselines |

The reserve is 20% of each worker's week, published with the queue. All of it is the operator's GPU time:
miners pay no submission fee.

## Simulation mode and network mode

In simulation mode, for local development, the GPU workers use `SimulatedStack`, a coarse model of a
memory-bound server, and every number a simulated stack shows comes from it. It exercises the whole protocol and is
not a prediction of H100 behaviour. In network mode the worker's VFIO provider runs the same pipeline on a
whole H100, and a calibration on that hardware sets the measured values in a new profile version.
