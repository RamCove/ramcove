"""A champion that was rolled back is shown as rolled back, not as the champion.

Its submission stays promoted in the record, but the dashboard, the submission page and the miner's own list
say it was rolled back, and the miners table no longer counts it as a promotion or shows its gain.
"""

from __future__ import annotations

import pytest
from ramcove_api.services import public, settlement
from ramcove_api.store.db import tx
from ramcove_api.store.schema import workers
from sqlalchemy import select

from .helpers import hotkey, make_ctx
from .test_winning_score_is_final import _crown

pytestmark = pytest.mark.db


@pytest.fixture
def ctx(tmp_path):
    return make_ctx(tmp_path)


def test_a_rolled_back_champion_is_shown_as_rolled_back(ctx):
    sid, _, _ = _crown(ctx)
    item = next(i for i in public.dashboard(ctx)["items"] if i["submission_id"] == sid)
    assert (item["state"], item["state_label"]) == ("promoted", "Champion")
    crowned_gain = item["bound_gain_ppm"]

    with tx(ctx.engine) as conn:
        pid = conn.execute(select(workers.c.profile_id).where(workers.c.id == "w-op-1")).scalar()
        settlement.suspend_and_rollback(conn, ctx, pid, "owner", "variance in its score", False)

    d = public.dashboard(ctx)
    item = next(i for i in d["items"] if i["submission_id"] == sid)
    assert (item["state"], item["state_label"], item["group"]) == ("rolled_back", "Rolled back", "closed")
    assert item["outcome"]["code"] == "rolled_back" and "then rolled back;" in item["outcome"]["summary"]
    assert d["counts"]["promoted"] == 0 and d["counts"]["closed"] >= 1
    # the miners table: not a promotion, and its gain no longer counts
    ss58, _ = hotkey("miner-ada")
    miner = next(m for m in d["miners"] if m["hotkey"] == public.mask_hotkey(ss58))
    assert miner["promoted"] == 0 and not miner["is_champion"] and miner["king_slots"] == []
    assert miner["best_bound_gain_ppm"] is None or miner["best_bound_gain_ppm"] < crowned_gain
    # the submission page and the miner's own list say the same
    page = public.submission_view(ctx, sid, None, set())
    assert (page["state"], page["state_label"]) == ("rolled_back", "Rolled back")
    assert page["outcome"]["code"] == "rolled_back"
    mine = next(i for i in public.my_submissions(ctx, ss58)["items"] if i["submission_id"] == sid)
    assert (mine["state_label"], mine["outcome"]["code"]) == ("Rolled back", "rolled_back")
