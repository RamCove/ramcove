# ADR 0016 — A champion's score is the score it won with

**Status:** accepted, 2026-12-02; amended 2026-12-03 (no calibration on any champion change). Amends ADR 0009
(how the champion's fixed score is set).

**Context.** ADR 0009 measured every new champion again when it was crowned: a calibration on each worker
(a search confirmed by three fresh 20-minute runs, the tighter cache budget, the short-request baseline and
the bank's answers), about four to five hours of GPU time during which the queue waited. The published score
then changed from the number the winner had won with to the calibrated one. On the H100 the same stack
measured 0.394 req/s once and 0.381 req/s the next time: a second measurement is another noisy sample, not a
truer number, and a score that moves after the crown is impossible for miners to follow.

**Decision.**
- A new champion's score is the score it won with: the previous champion's score times `1 + G_bound`,
  published when it is crowned and never measured again.
- Its winner checks already measured, on the worker that judged it and under the same rules, the baselines a
  calibration would: the tighter-budget reading (memory evidence), the short-request result, accuracy under
  load (readings and soak) and its answers (screening and evaluation). That worker keeps them; no
  calibration runs.
- Only version 0, the tuned baseline, is measured on its own, once when the profile version starts.

**Amendment, 2026-12-03: no calibration on any champion change.** A champion whose winner checks never ran
still triggered a calibration (about 2.5 hours on the H100 for champion v3): its tighter-budget capacity,
short-request result and accuracy under load did not exist.
- Each champion carries its baselines on its own record; every worker of the profile takes them from there,
  including a worker that joins later.
- A champion whose winner checks never ran carries the baselines of the champion it was compared against,
  the tighter-budget capacity scaled by the same gain as its score; its answers are its own.
- A rollback restores the baselines of the restored version.
- Only a champion without baselines is measured: the tuned baseline, once, at profile setup (or when a new
  profile version changes the rules).

**Consequences.** A promotion costs no GPU time and the queue goes on at once; the published score never
changes. The bar now rests on a winner's own reading rather than a stricter confirmation: a lucky reading
raises the bar a little for the next challenger. The 5% margin and the second reading in the 5–9% band are
what absorb that noise; a noise study on the profile's hardware should confirm that they are wide enough.
