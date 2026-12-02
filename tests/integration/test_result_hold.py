"""With a hold configured, a finished result that did not win waits a few minutes before it is final; while it
waits nothing about it is public. Then it is final as measured."""

from __future__ import annotations

import dataclasses
from datetime import timedelta

import pytest
from ramcove_api.services import control, public
from ramcove_api.store.db import now, tx
from ramcove_api.store.schema import submissions
from sqlalchemy import update

from .helpers import admit_submission, bring_workers_online, drain, make_ctx, state, submit_fixture

pytestmark = pytest.mark.db


@pytest.fixture
def ctx(tmp_path):
    base = make_ctx(tmp_path)
    return dataclasses.replace(base, settings=dataclasses.replace(base.settings, result_hold_s=180))


def test_a_result_that_did_not_win_is_held_then_final(ctx):
    bring_workers_online(ctx)
    sub = submit_fixture(ctx, "miner-bao", "evict-quarter")
    admit_submission(ctx, sub["submission_id"], "miner-bao")
    drain(ctx)
    sid = sub["submission_id"]
    held = state(ctx, sid)
    assert held.state == "result_held" and held.outcome_code, (held.state, held.outcome_code)

    # while held: "Finalizing" everywhere, with no score, outcome, reading or report body
    row = next(i for i in public.dashboard(ctx)["items"] if i["submission_id"] == sid)
    assert row["state_label"] == "Finalizing"
    assert row["bound_gain_ppm"] is None and row["first_gain_ppm"] is None and row["outcome"] is None
    view = public.submission_view(ctx, sid, None, set())
    assert view["outcome"] == {"code": None, "summary": None}
    assert all(c["challenger_milli_rps"] is None for c in view["comparisons"])
    assert all(p["body"] is None for p in view["reports"] if p["kind"] == "full")
    assert public.dashboard(ctx)["rejection_reasons"] == []  # not rejected yet: still finalizing

    # within the hold a tick leaves it; after the hold it is final, as measured
    assert control.tick(ctx)["results_released"] == 0
    with tx(ctx.engine) as conn:
        conn.execute(
            update(submissions)
            .where(submissions.c.id == sid)
            .values(updated_at=now() - timedelta(seconds=181))
        )
    assert control.tick(ctx)["results_released"] == 1
    final = state(ctx, sid)
    assert final.state == "not_promoted" and final.outcome_code == held.outcome_code
    row = next(i for i in public.dashboard(ctx)["items"] if i["submission_id"] == sid)
    assert row["outcome"]["code"] == held.outcome_code
