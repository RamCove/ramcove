# ADR 0017 — Each hotkey submits once

**Status:** accepted, 2026-12-03. Amends ADR 0015 (free submissions) and the intake limits in the protocol
spec.

**Context.** Submitting is free (ADR 0015), and an evaluation takes the worker about two hours, so one H100
evaluates about a dozen submissions a day. Until now a hotkey could submit again as soon as its last submission
finished. With a low registration fee, one miner could register a few hotkeys and keep several submissions in
the queue at once, and a single hotkey could submit over and over; either way the queue fills with one
miner's attempts and everyone else waits.

**Decision.** On the Bittensor networks each hotkey submits once. A hotkey is used once one of its submissions
joins the queue or the free waiting list; after that the free checks refuse it (`hotkey_used`) and so does
joining the queue. A submission refused by the free checks, or withdrawn before it joined, leaves the hotkey
unused. Every submission therefore costs one registration, the subnet's own price of entry, which the subnet
can raise. One active submission per lineage name still holds, and a lineage may move to a new hotkey. The
development chain is exempt, because its published demo keys resubmit; `RAMCOVE_SINGLE_USE_HOTKEYS` sets the
rule explicitly.

**Consequences.** Each attempt costs a registration, so spamming the queue costs TAO in proportion. A winner's
hotkey keeps earning while it stays registered; its next submission comes from a new hotkey. Miners keep a
hotkey per attempt; the free checks report a used hotkey before a submission takes a queue place.
