# RamCove protocol, as implemented

Version 0.1 of the implementation. Every rule below exists in code; the "where" note names the module that
owns it. Provisional values live in an immutable profile
version (`config/profiles/ramcove-p1@1.2.0.json`) whose hash is recorded with every admission, comparison and
promotion.

**Provisional values.** Runtimes, thresholds, capacities and costs are planning values until a calibration
on the profile's hardware replaces them in a new profile version.

## 1. Profile

A profile fixes everything that affects a raw capacity number: model repository and revision, engine
repository, tag and commit, image digests, driver and firmware, the single GPU model (Profile 1: H100 PCIe 80 GB), the candidate VM
(16 cores, 64 GiB, no swap, no network), context limit, decoding, workloads, gates, the replacement rule,
deadlines and the deployment mode. Different hardware is a different profile; scores never
share a leaderboard. *Where: `ramcove_protocol.rules`.*

## 2. Submission lifecycle

States and the events between them are a single table (`ramcove_protocol.state`). Terminal states never move
again, except that an upheld appeal reopens a rejected review.

```
preflight_passed [→ waitlisted ⇄ invited] → admitted → screening → eval_queued → evaluating
  → ready_for_promotion → promoted
  (a winner: evaluating → in_review → ready_for_promotion)
  (only if the profile sets reproduce_winners: evaluating → reproduce_queued → reproducing → [in_review →] ready_for_promotion)
```

Exits: `rejected_preflight`, `rejected_screen`, `not_promoted`, `review_rejected`, `expired_unregistered`,
`operator_failed`, `withdrawn`. Submitting is free at every step (ADR 0015).

### 2.1 Free preflight

No candidate code is executed. Checks: archive size (20 MiB, 80 MiB unpacked, 2,000 entries), tar safety
(no absolute paths, no `..`, no symlinks, hard links or device nodes, no duplicate entries, bounded gzip
output), required manifest fields, hotkey signature over the artifact hash, profile version, allowed and
forbidden paths from the diff, declared licences, exact duplicates and cosmetic duplicates (normalized
diff hash). No daily limit, but a hotkey refused for an exact or cosmetic duplicate cannot send again for 24 hours (`duplicate_lock`, ADR 0019); other refusals can be fixed and sent again at once. One active submission per lineage. On the Bittensor networks each hotkey submits
once (ADR 0017): a hotkey whose submission joined the queue or the waiting list is refused here
(`hotkey_used`) and again at admission; one whose submission never joined stays unused.
*Where: `ramcove_protocol.preflight`, `ramcove_api.services.intake`.*

### 2.2 Admission, free

Submitting is free: there is no fee, quote, payment, receipt, refund or credit (ADR 0015). A submission that
passed preflight joins the queue with `intake.admit` when all hold: its hotkey is registered on the subnet
(preflight needs no registration), the profile version is unchanged, admissions are open, a safe and ready
worker exists for its kind of artifact, and the booked work plus one more booking fits the published
capacity. The admission key is the finalized block at admission and the order of admission within that
block; it is assigned under a lock, so keys are unique, and it orders testing and promotion. The service
returns a signed admission record (`ramcove.admission/1`) and creates the screening job in the same
transaction. *Where: `ramcove_api.services.intake`, `ramcove_protocol.reservation`.*

### 2.3 Waiting list

If capacity is fully booked the submission joins a free waiting list ordered by when it was waitlisted.
Invitations last 24 hours; an invited submission joins the queue with the same call, and a missed invitation
returns the entry to the back of the list. *Where: `ramcove_api.services.intake`, `control`.*

### 2.4 Withdrawal

A miner may withdraw at any time before promotion; nothing is owed either way.

### 2.5 Screening

A bounded stage in an isolated environment. It may reject only for decisive failures: a build
failure reproduced on a second clean build, no engine start within 5 minutes, crashes or more than 5%
errors, output-contract failures above 5%, peak GPU memory above the ceiling, or smoke accuracy more than
15 points below the champion (a gap at least four standard errors wide on 200 items). **Speed and capacity
are never judged here.** Every rejection publishes a machine-readable error report.

Screening takes about 10 minutes of GPU time and asks the 200 screening questions of the week's question
bank (section 2.8).

### 2.6 The champion's fixed score

A champion's score is **the score it won with**: the previous champion's score times one plus its bound
gain, published when it is crowned and never measured again. Its evaluation already compared it with the
previous champion on the same worker under the same rules, and measuring the same stack again only gives
another noisy sample.

**A champion carries its baselines, and a champion change never calibrates.** Besides the score, an
evaluation sets a challenger against the champion's tighter-budget capacity (the memory-evidence reading),
its short-request (P-ctl) result, its accuracy under load, its memory figures and its answers to the bank.
These live on the champion record (`champions.baselines`), and every worker of the profile takes them from
there; workers of one profile run the same GPU model, so one set holds on each.

- A winner's winner checks measured them on the worker that judged it, under the same rules, and its
  screening and evaluation answered the bank.
- A champion whose winner checks never ran carries the baselines of the champion it was compared against:
  the tighter-budget capacity scaled by the same gain as its score, the rest as they were. Its answers are
  its own, from its screening and evaluation.
- An emergency rollback restores the baselines of the version it restores. A calibration still running at
  the rollback (only possible for a champion from before champions carried their baselines) is cancelled,
  and its worker stops it at its next progress report.

Only a champion without baselines is measured: version 0, the tuned baseline, once when the profile (or a
new profile version with new rules) is set up. The first worker to measure it stores the result on the
champion, and every other worker takes it. *Where: `ramcove_api.services.settlement.champion_baselines`,
`ramcove_api.services.queue.give_baselines`, `ramcove_evaluator.pipeline.calibrate`.*

### 2.7 One evaluation

The reading below is **reading rule 1.0**. A profile version can select **rule 2.0, paired traffic**, instead (`reading` section; ADR 0020): the champion and every challenger in a question-bank period run the same secret schedules, the challenger 6.09% faster, and it must keep at least the champion's share of requests within the limits on every schedule.

One **reading** against the fixed score first: single runs step up a 3% grid from that score until one fails,
up to the top of the grid; the reading is the highest rate that passed. The replacement rule (section 4)
decides, with a second reading only when the first is close to the margin. Only a challenger whose readings
clear the rule then runs offline quality (paired against the champion's answers on the same fresh items, and
against the frozen reference; ADR 0018); failing it ends the evaluation without a win. A challenger below the
champion's score skips the quality pass, which cannot change its result. A winner then runs the winner
checks once each: pooled band attainment over its passing runs,
memory evidence (a tighter-budget reading that misses the margin gets one more), P-ctl, P-live at 90% of
its capacity, and a 1-hour soak at 90%.

A winner is held before promotion while its criteria are checked; an automatic check marks native code
in the change, third-party components, or a reported flag for closer attention. A profile can set
`reproduce_winners`, which has a worker of
another evaluation group repeat the reading once before promotion; it is off by default. *Where: `ramcove_evaluator.pipeline`, `ramcove_api.services.queue`.*

### 2.8 The operator's question bank

The operator platform builds one secret bank per profile every 7 days (from 2026-09-21 00:00 UTC): 200
screening questions, the profile's quality questions (4,000; 1,000 from Profile 1.4.0) and the traffic scripts of the capacity readings. Each week's
seed is an HMAC of the operator's secret with the profile and the week number. The bank's fingerprint is
recorded in the public audit log a day before the week starts; jobs in the week receive the week's seed,
never the secret; the seed is published when the week ends, so anyone can rebuild the bank and check the
fingerprint. The champion answers each bank once per worker, and every evaluation in the week compares the
challenger's answers with those. A newly crowned champion already answered the week's quality
questions in its own evaluation (the same artifact, questions and answer seed, under the same profile): its
calibration reuses those answers, kept privately with that evaluation, and asks only the 200 screening
questions. After a bank rotation the questions differ, so it answers the new bank in full. Each reading's traffic mixes the bank's scripts with its own beacon seed.
*Where: `ramcove_protocol.bank`, `ramcove_evaluator.bank`, `ramcove_api.services.banks`.*

## 3. Measurement

### 3.1 Qualified serving capacity

The highest offered request rate (open-loop Poisson arrivals) at which runs pass the per-run gates, with
the pooled gates passing across them. For a challenger it is one reading (two in the undecided band); a
champion keeps the score it won with. Only the tuned baseline's score is confirmed by three fresh runs.

- **Per-run gates:** ≥ 95% of *offered* requests qualified; ≤ 0.5% errored, rejected or past deadline; no
  upward drift in time-to-first-token between the second and last quarter (ignored below the base TTFT
  limit); memory, host RAM and network ceilings respected.
- **Pooled gates:** ≥ 90% qualified in every context band; quality non-inferior; answer length not shorter.
- Every scheduled request counts, including those never started.

### 3.2 Grid and boundaries

Rates are `base × (1 + step)^k` for integer `k` in a finite range. Confirmed capacity: ascend in jumps of
three grid steps, bisect, then confirm three fresh runs at one step below the edge, then further steps down
until a level passes. No pass at the lowest rate ⇒ `below_grid`; a pass at the ceiling ⇒ `at_grid_ceiling`
(conservative). A challenger's reading uses the grid built on the champion's fixed score: it starts at
`k = 0` and steps up while each run passes. A failure at `k = 0` is followed by one run at `k = −1`: a pass
gives a measured negative gain (`below_champion_measured`); a failure there means it did not reach the
score (`below_champion`, no rate). It is
not cut short, because a winner's gain may later be set against a newer champion by arithmetic.
*Where: `ramcove_evaluator.capacity`.*

### 3.3 Quality

Each challenger is compared with the current champion **and** with a frozen quality reference belonging to
the profile version, on the same items, plus absolute per-group floors and an answer-length floor. Small
permitted losses therefore cannot accumulate across generations. Paired comparisons use matched items;
unpaired comparisons are labelled and use the wider interval. *Where: `ramcove_protocol.scoring`.*

### 3.4 Memory evidence (ADR 0007)

Three kinds of evidence, none of which proves causation:

1. **Tighter budget:** with the cache budget cut by a quarter, the challenger's reading against the
   champion's fixed score at that budget must still exceed the replacement margin.
2. **External accounting:** the resumable idle-conversation capacity must improve by at least the margin.
   Recomputation per qualified request is reported but is never sufficient on its own, because a faster
   stack also recomputes less.
3. **Declared mechanism:** the manifest declares whether the change acts on cache storage, retention,
   allocation or admission, and is confirmed against the code.

Validation against known memory methods and compute-only changes is part of the calibration on the profile's
hardware.

### 3.5 Units

P-mem capacity is requests per second. P-live schedules **conversations** per second
(`rps / mean turns`), releases a later turn only after the previous answer completes plus think time, and
counts every remaining turn of a conversation as offered and unqualified when an answer misses its
deadline, so a slow system cannot hide demand.

## 4. Replacement rule

```
G = R_challenger / S_champion − 1        one reading R against the fixed score S on the same worker
G ≤ δ          the champion stays
G ≥ δ_clear    the challenger wins
otherwise      one more reading G₂ with fresh tests; the challenger wins only if (G + G₂) / 2 > δ
a winner must also pass every quality gate and winner check
```

Initial values: δ = 5%, δ_clear = 9%, grid step 3%, grid from −8 to +16 steps. Gains are compared in
integer parts per million, so exactly 5% does not win. Ties keep the incumbent. Each attempt needs a new
submission with a changed artifact and fresh tests; readings are never pooled across attempts.
*Where: `ramcove_protocol.scoring.replacement_decision`.*

## 5. Order, leases and settlement

- **Dispatch order:** oldest admission key first among compatible queued jobs.
- **Completion order:** free. Workers run different submissions at once.
- **Promotion order:** admission order. A later submission cannot be promoted while *any* earlier
  admission is still active, whatever stage it is in. Priority is lost only at a terminal state; leases
  bound every running stage, so the barrier always releases.
- **Leases:** 2 h screening, 24 h evaluation, 8 h reproduction. An expiry requeues the job once at the
  same admission key; a second expiry ends the submission as an operator failure.
- **Reservations:** each admission books screening plus the expected work of one evaluation (2.41
  GPU-hours with the current values) until its result is known. Admissions stop when booked work
  reaches two weeks at 80% availability; the rest of the time is the reserve for winners' checks, new
  champions' scores, downtime and reruns. The cap limits the queue's length; it is not a submission window,
  and a submission in the queue is always evaluated.
- **Promotion:** an atomic check-and-set on the champion pointer. A queued challenger runs against the
  champion that is current when its turn comes. A winner measured against an older champion is re-compared
  by arithmetic, `(1 + G) / (1 + G_new) − 1` for each champion crowned in between: it keeps its place if the
  result still exceeds the margin and ends as not promoted otherwise. Nothing is measured again. Only a rule
  change or a rollback in between runs the evaluation again, at the same key.
*Where: `ramcove_protocol.settlement`, `ramcove_protocol.reservation`, `ramcove_api.services.queue`, `settlement`.*

## 6. Champion, weights and registration

- King of the hill (ADR 0011, ADR 0013). Each profile keeps a queue of five kings; King #1 is the current
  champion. A challenger that beats King #1 becomes the new King #1, every king moves down one place, and King
  #5 leaves the queue. Each king below King #1 earns 20% of the profile's miner allocation, and King #1 earns
  the rest, including the share of every empty slot: 100%, then 80/20, 60/20/20, 40/20/20/20 and 20% each as
  the queue fills (`slot_shares`). A king that is suspended, retired,
  excluded or not registered keeps its place and its share burns; a rolled-back king leaves the queue and the
  kings below it move up. Kings never receive operator or validator emissions.
- The champion is **the complete stack that was actually tested**, with attribution for the components it
  contains. A later champion may supersede earlier components; the code does not claim that all historical
  patches accumulate.
- Registration is not needed to preflight. It is needed to join the queue and to receive weight: a winner
  whose hotkey is no longer registered at approval waits in `ready_for_promotion` until it is registered
  again, within a published grace period. The incumbent keeps earning meanwhile. If the grace ends, the successor expires and the
  incumbent stays.
- Rewards follow the hotkey, resolved to a UID at each weight publication, so a reused UID number never
  redirects a reward.
- With only the tuned baseline, the whole allocation is proposed for the operator UID, which the chain burns,
  and so is the share of an ineligible or unregistered king. A plan with any burn keeps the writer disabled
  until that mechanism is verified on a testnet; a plan that pays every share to kings does not need it.
*Where: `ramcove_protocol.weights`, `ramcove_api.services.settlement`.*

## 7. Evaluation and weights

- Evaluation is operator-run. The operator's workers evaluate every submission against the champion's one
  published score (the score it won with). Workers run by one party are **parallel**, not independent.
- Every tempo the controller signs a weight document from the latest weight plan: the share of the miner
  allocation per hotkey, the burn hotkey, the chain and netuid, and a validity window of two tempos.
  `GET /v1/weights/latest` serves it only to validators: each read is signed with the validator's hotkey
  over `fetch_payload` (hotkey, method, path, timestamp; ±120 s), and the hotkey must hold a validator permit.
  The public site shows the king queue and the plan's status, not the weights by hotkey. *Where:
  `ramcove_protocol.weight_document`, `ramcove_api.services.weight_documents`,
  `ramcove_api.services.validator_access`.*
- Every validator, the operator's included, submits weights with `ramcove-validator`. It checks the signature
  against the operator key pinned per network, the chain, netuid and window, and that the burn goes to the
  subnet operator. It maps hotkeys to UIDs from its own chain read and submits; anything missing or wrong means
  no submission. Validators other than the operator rely on the operator's scores and do not re-run evaluations.
  *Where: `ramcove_validator`.*
- Signatures prove authorship and integrity, never honest measurement. The replay inputs are published so
  the arithmetic can be recomputed by anyone.
- A profile can set `reproduce_winners` to have a worker of another evaluation group repeat a winner's reading
  before promotion; it is off by default.

## 8. Cost of evaluation

Submitting is free (ADR 0015). The operator bears the evaluation workers' GPU time; nothing is charged,
refunded or credited to a miner. The queue protects that budget: the two-week capacity cap, a registered
hotkey to join, each hotkey submitting once (ADR 0017), and one active submission per lineage.

## 9. Randomness and audit

A comparison record naming the champion version, the challenger, the worker and a **future** drand round is
anchored before that round exists; the seed is the hash of the round's randomness and the comparison
identifier. Missing rounds roll forward by a fixed rule; a voided reading is published with its reason and
its exposed tests are never reused. A second reading uses the same round with the suffix `:reading1`. Block hashes are not treated as unbiased randomness.

Every consequential transition is appended to a hash-chained audit log that a database trigger protects
from updates, deletes and truncation. The chain makes silent edits detectable; it does not prove that the
recorded decisions were fair.
