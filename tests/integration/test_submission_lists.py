"""The public lists cover every submission and every miner, a page at a time: a miner finds a submission by its
id, its lineage, a hotkey (full or masked) or a UID, filters by status and sorts, however many there are."""

from __future__ import annotations

from datetime import timedelta

import pytest
from ramcove_api.services import public
from ramcove_api.store.db import now, tx
from ramcove_api.store.schema import submissions
from sqlalchemy import update

from .helpers import hotkey, make_ctx, submit_fixture

pytestmark = pytest.mark.db


def _set(ctx, sid: str, **values) -> None:
    with tx(ctx.engine) as conn:
        conn.execute(update(submissions).where(submissions.c.id == sid).values(**values))


@pytest.fixture
def world(tmp_path):
    """Four submissions from three miners, in different states, with distinct activity times."""
    ctx = make_ctx(tmp_path)
    at = now()
    # ada #1 won, ada #2 is still finalizing a high gain, bao did not win, cyd waits in the queue; each is moved
    # on before the next is sent (a miner has one active submission at a time)
    sent = [
        ("miner-ada", "fragmentation-aware-allocator", 0, dict(state="promoted", bound_gain_ppm=40_000, m=4)),
        (
            "miner-ada",
            "fragmentation-aware-allocator",
            1,
            dict(state="result_held", bound_gain_ppm=900_000, m=1),
        ),
        ("miner-bao", "evict-quarter", 0, dict(state="not_promoted", bound_gain_ppm=-20_000, m=3)),
        ("miner-cyd", "native-paged-kv-kernel", 0, dict(state="admitted", m=2)),
    ]
    ids = []
    for key, fx, variant, values in sent:
        sid = submit_fixture(ctx, key, fx, variant=variant)["submission_id"]
        minutes = values.pop("m")
        _set(ctx, sid, **values, updated_at=at - timedelta(minutes=minutes))
        ids.append(sid)
    return ctx, ids


def ids_of(page: dict) -> list[str]:
    return [i["submission_id"] for i in page["items"]]


def test_a_submission_is_found_by_id_lineage_hotkey_masked_hotkey_or_uid(world):
    ctx, ids = world
    bao_hk = hotkey("miner-bao")[0]
    with tx(ctx.engine) as conn:
        uid = ctx.chain(conn).hotkey_uid_map(ctx.settings.netuid)[1][bao_hk]
    lineage = public.submissions_page(ctx, q=ids[2])["items"][0]["lineage"]

    assert ids_of(public.submissions_page(ctx, q=ids[2][-10:])) == [ids[2]]
    assert ids[2] in ids_of(public.submissions_page(ctx, q=lineage.upper()))
    for q in (
        bao_hk,
        bao_hk[:8],
        public.mask_hotkey(bao_hk),
        f"{bao_hk[:6]}...{bao_hk[-4:]}",
        f"uid {uid}",
        f"#{uid}",
    ):
        assert ids_of(public.submissions_page(ctx, q=q)) == [ids[2]], q

    nothing = public.submissions_page(ctx, q="no-such-thing")
    assert nothing["total"] == 0 and nothing["items"] == [] and nothing["pages"] == 1
    # the query is text, never a pattern: "s%b" and "s_b" would match every "sub_…" id as patterns
    assert public.submissions_page(ctx, q="s%b")["total"] == 0
    assert public.submissions_page(ctx, q="s_b")["total"] == 0
    assert public.submissions_page(ctx, q="sub_")["total"] == len(ids)  # a literal underscore still matches


def test_the_status_filters_split_every_submission_and_match_the_dashboard_counts(world):
    ctx, ids = world
    counts = public.dashboard(ctx)["list_counts"]
    totals = {s: public.submissions_page(ctx, status=s)["total"] for s in public.LIST_STATUSES}
    assert totals == {s: counts[s] for s in public.LIST_STATUSES}
    assert sum(totals.values()) == public.submissions_page(ctx)["total"] == counts["all"] == len(ids)
    assert ids_of(public.submissions_page(ctx, status="king")) == [ids[0]]
    assert ids_of(public.submissions_page(ctx, status="evaluating")) == [ids[1]]
    assert ids_of(public.submissions_page(ctx, status="rejected")) == [ids[2]]
    assert ids_of(public.submissions_page(ctx, status="queued")) == [ids[3]]
    # a filter and a search together
    ada = hotkey("miner-ada")[0]
    assert ids_of(public.submissions_page(ctx, status="king", q=ada)) == [ids[0]]


def test_sorting_by_gain_never_places_a_result_by_a_gain_that_is_not_public_yet(world):
    ctx, ids = world
    page = public.submissions_page(ctx, sort="gain")
    # public gains first, best first; the finalizing result (its 90% gain unpublished) sorts with no gain
    assert ids_of(page)[:2] == [ids[0], ids[2]]
    held = next(i for i in page["items"] if i["submission_id"] == ids[1])
    assert held["bound_gain_ppm"] is None and held["state_label"] == "Finalizing"
    assert ids_of(page).index(ids[1]) >= 2

    assert ids_of(public.submissions_page(ctx, sort="updated")) == [ids[1], ids[3], ids[2], ids[0]]
    newest = ids_of(public.submissions_page(ctx, sort="newest"))
    assert newest == list(reversed(ids_of(public.submissions_page(ctx, sort="oldest"))))


def test_pages_cover_every_submission_once(world):
    ctx, ids = world
    first = public.submissions_page(ctx, size=3)
    assert (first["total"], first["pages"], len(first["items"])) == (4, 2, 3)
    second = public.submissions_page(ctx, size=3, page=2)
    assert sorted(ids_of(first) + ids_of(second)) == sorted(ids)
    # past the end: the last page
    assert public.submissions_page(ctx, size=3, page=99)["page"] == 2


def test_every_miner_is_listed_searchable_and_sortable(world):
    ctx, _ = world
    d = public.dashboard(ctx)
    page = public.miners_page(ctx)
    assert page["total"] == d["miners_total"] == 3
    ada = public.mask_hotkey(hotkey("miner-ada")[0])
    bao_hk = hotkey("miner-bao")[0]
    assert public.miners_page(ctx, sort="sent")["items"][0]["hotkey"] == ada
    assert public.miners_page(ctx, sort="won")["items"][0]["hotkey"] == ada
    # the held 90% gain is not public: ada's best is the 4% win
    assert public.miners_page(ctx, sort="gain")["items"][0]["best_bound_gain_ppm"] == 40_000
    found = public.miners_page(ctx, q=public.mask_hotkey(bao_hk))
    assert [m["hotkey"] for m in found["items"]] == [public.mask_hotkey(bao_hk)]
    assert public.miners_page(ctx, q=bao_hk[:7])["total"] == 1
    assert public.miners_page(ctx, q="no-such-miner")["total"] == 0
    assert all("…" in m["hotkey"] for m in page["items"])  # masked


def test_a_best_gain_of_zero_ranks_above_a_negative_one(world):
    ctx, ids = world
    _set(ctx, ids[2], bound_gain_ppm=0)  # bao: 0.00%
    _set(ctx, ids[3], state="not_promoted", bound_gain_ppm=-50_000)  # cyd: -5.00%
    ranked = [m["hotkey"] for m in public.miners_page(ctx)["items"]]
    bao, cyd = (public.mask_hotkey(hotkey(k)[0]) for k in ("miner-bao", "miner-cyd"))
    assert ranked.index(bao) < ranked.index(cyd)
    assert [m["hotkey"] for m in public.dashboard(ctx)["miners"]] == ranked
