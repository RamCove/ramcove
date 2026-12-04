"""What the public views call simulated: a score carried over from an earlier deployment (no calibration job in this
database) is a real measurement when a GPU worker that is not simulated holds it; the fixed flags follow the run
mode instead of always saying simulated."""

from __future__ import annotations

import pytest
from ramcove_api.services import public
from ramcove_api.store.db import tx
from ramcove_api.store.schema import workers
from sqlalchemy import update

from .helpers import bring_workers_online, make_ctx

pytestmark = pytest.mark.db


@pytest.fixture
def ctx(tmp_path):
    c = make_ctx(tmp_path)
    bring_workers_online(c, ids=("w-op-1",))
    return c


def test_a_carried_over_score_held_by_a_real_gpu_worker_is_not_labelled_simulated(ctx):
    # nothing measured yet: the score is not an H100 measurement
    assert public.overview(ctx)["champion"]["capacity_simulated"] is True
    # a simulated worker holding it does not make it real
    with tx(ctx.engine) as conn:
        conn.execute(update(workers).values(calibrated_champion_version=0))
    assert public.overview(ctx)["champion"]["capacity_simulated"] is True
    # a GPU worker holding the carried-over score: real, though this database has no calibration job
    with tx(ctx.engine) as conn:
        conn.execute(update(workers).values(provider="container-gpu"))
    assert public.overview(ctx)["champion"]["capacity_simulated"] is False
    assert public.profile_detail(ctx)["champion"]["capacity_simulated"] is False


def test_the_fixed_flags_follow_the_run_mode(ctx):
    assert ctx.settings.simulated_chain
    assert public.dashboard(ctx)["simulated"] is True
    assert all(c["simulated"] is True for c in public.overview(ctx).get("champions", []))
    import dataclasses

    ctx.settings = dataclasses.replace(ctx.settings, network="test")
    assert not ctx.settings.simulated_chain
    assert public.dashboard(ctx)["simulated"] is False
