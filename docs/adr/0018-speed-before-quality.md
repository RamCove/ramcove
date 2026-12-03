# ADR 0018 — The reading comes before the quality pass

**Status:** accepted, 2026-12-03. Amends ADR 0009 (one evaluation against a fixed score): the order inside the
evaluation.

**Context.** An evaluation answered the week's 4,000 bank questions first and measured capacity second. On
the H100 the quality pass is the longest step: 3,200 of the questions are long-context, and answering them
took about 85 minutes of the roughly two hours an evaluation took. Most challengers then failed their first
capacity run at the champion's score, and for them the quality pass could not change anything: a challenger
below the champion's score loses whatever its answers are.

**Decision.** The capacity reading runs first. The quality pass runs only for a challenger whose readings
clear the replacement rule; failing it ends the evaluation without a win, exactly as before. A challenger
whose reading does not clear the rule ends after the reading, and its result records quality as not
measured. Screening is unchanged: its 200 questions still stop a broken stack before any capacity is
measured. The winner checks are unchanged and still follow the quality pass.

**Consequences.** A losing evaluation takes about 30 to 40 minutes instead of about two hours, so a worker
evaluates three to four times as many submissions a day; a winner's evaluation takes as long as before.
Nothing that decides a win changes: every winner still passes the same quality gate and winner checks. A
losing result no longer reports offline accuracy. The booking per admission stays at its upper bound.
