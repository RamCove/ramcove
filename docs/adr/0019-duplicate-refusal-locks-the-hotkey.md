# ADR 0019: A refused duplicate locks the hotkey for a day

Status: accepted, 2026-12-04

## Context

The free checks refuse a submission whose code was already submitted: identical bytes (`exact_duplicate`) or
the same patch after whitespace normalization (`cosmetic_duplicate`). A refusal leaves no submission behind,
so the hotkey stays unused (ADR 0017) and could send again at once, for example with a cosmetic edit, to have
the same idea measured again. Each measurement is a fresh draw of traffic, so re-rolling the same code is a way
to win on noise rather than on a better engine.

## Decision

A hotkey whose submission is refused as an exact or cosmetic duplicate cannot submit again for 24 hours. The
free checks refuse it with `duplicate_lock`, naming the time it can send again. The lock is read from the audit
log, where every refusal is already recorded with its error codes, so no new state is kept. Other refusals
(archive format, manifest, signature, paths, licences, a used or excluded hotkey) do not lock: they are usually
packaging mistakes that a miner fixes and sends again at once.

## Consequences

- A miner who resends known code waits a day before that hotkey can submit anything.
- A refused duplicate sent again during the lock is refused again and restarts the 24 hours.
- The lock is per hotkey. Since each hotkey submits once and joining the subnet costs a registration fee, using
  another hotkey to avoid it is not free.
