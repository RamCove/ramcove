"""What a miner changed is the miner's until it wins: public views name a submission by its lineage, the
author still sees its own description, and a champion's description is public with its code."""

import pytest
from ramcove_api.services import public
from ramcove_api.store.db import tx
from ramcove_api.store.schema import submissions
from sqlalchemy import update

from .helpers import admit_submission, bring_workers_online, hotkey, make_ctx, submit_fixture

pytestmark = pytest.mark.db


@pytest.fixture
def ctx(tmp_path):
    return make_ctx(tmp_path)


def test_the_description_is_private_until_the_submission_is_a_champion(ctx):
    bring_workers_online(ctx)
    sub = submit_fixture(ctx, "miner-ada", "fragmentation-aware-allocator")
    admit_submission(ctx, sub["submission_id"], "miner-ada")
    sid = sub["submission_id"]

    row = next(i for i in public.dashboard(ctx)["items"] if i["submission_id"] == sid)
    assert row["method"] is None and row["mechanism"] is None and row["lineage"]
    assert public.submission_view(ctx, sid, None, set())["method"] is None
    author = hotkey("miner-ada")[1].ss58_address
    assert public.submission_view(ctx, sid, author, {"miner"})["method"]

    with tx(ctx.engine) as conn:
        conn.execute(update(submissions).where(submissions.c.id == sid).values(state="promoted"))
    row = next(i for i in public.dashboard(ctx)["items"] if i["submission_id"] == sid)
    assert row["method"] and public.submission_view(ctx, sid, None, set())["method"]
