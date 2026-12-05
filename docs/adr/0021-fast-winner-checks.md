# ADR 0021: Fast winner checks

Status: accepted, 2026-12-05. Selectable per profile version; earlier profile versions keep their checks.

## Context

The first challenger to clear a paired reading on the H100 PCIe spent 6 h 46 min in evaluation. The time went
to work that could no longer change the outcome, and to long fixed-length runs:

- The context-band check failed (band 3 at 89.7%, the floor is 90%). That check uses only the reading's own
  runs, so its answer was known when the reading ended. The evaluation still answered the quality questions,
  ran the memory evidence, the short-request and conversation runs and a 60-minute soak: five more hours.
- The quality pass asks 4,000 questions. They hold about 46.5 million prompt tokens; at the H100 PCIe's prefill
  rate (64 questions in flight) that is about 90 minutes, and the champion answers the same questions once per
  period, another 90 minutes for the first challenger that needs them.
- The short-request, conversation and soak runs take 10, 20 and 60 minutes.

A real winner needed about four hours; a challenger that failed a late check, up to seven.

## Decision

A profile version selects its winner checks in a `checks` section. Without one, a challenger whose reading
clears runs every check at the original lengths, as before; such profiles keep their exact JSON and rule hash.

Checks rule 1.0 (`{"version": "1.0", "short_request_minutes": 5, "live_minutes": 10, "soak_minutes": 20,
"stop_at_first_failure": true}`):

- **Cheap checks first, stop at the first failure.** After a reading that clears: the context bands (from the
  reading's runs, no GPU time), the memory evidence, question quality, the short-request run, the conversation
  run, the soak. A challenger stops at the first check it fails; the checks after it are recorded as not run.
  Who wins does not change: a winner still passes every check.
- **Shorter runs.** Short requests 5 minutes, real conversations 10 minutes, soak 20 minutes, each at the same
  rate as before. The accuracy-under-load gate still pools the reading's runs and the soak.
- **Fewer quality questions.** The profile's question bank asks 1,000 quality questions (800 long-context, 200
  general) instead of 4,000. The screening questions are unchanged.

Profile 1.4.0 on the H100 PCIe is Profile 1.3.0 (reading rule 2.0) with checks rule 1.0 and the 1,000-question
bank.

The champion's saved answers for a period are reused only if they fit the bank's questions: two profile versions
with different question counts build different banks under the same bank id.

## Consequences

- A real winner's evaluation drops from about four hours to about one hour fifty minutes; a challenger that fails
  a check stops soon after it (one that fails the context bands, right after the reading). The champion's
  once-per-period answers drop from about 90 minutes to about 23.
- The quality gate is weaker against small losses. With 1,000 questions the lower bound on the difference from the
  champion is about twice as wide as with 4,000; on the first cleared reading it would have been about 0.1 point
  wide against a 2-point margin (3 points per group), so a real loss of quality still fails.
- The soak sees 20 minutes of sustained load instead of 60: slower leaks or drift may not show. The
  accuracy-under-load sample is smaller and its bound wider.
- Switching back is a profile switch: Profile 1.3.0 keeps the original checks.
