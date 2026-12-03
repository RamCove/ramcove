"""The hotkey -> UID map shown next to masked hotkeys: a request never waits on the chain for it once it has been
read; a stale map is served at once while a single background read replaces it."""

from __future__ import annotations

import threading
import time
import types

import pytest
from ramcove_api.services import public

NETUID = 65_000  # an example subnet number
KEY = ("test", NETUID)


class SlowChain:
    """The first read answers at once; later reads wait for ``gate`` (a slow node), then answer or fail."""

    def __init__(self, fail_later: bool = False) -> None:
        self.calls = 0
        self.gate = threading.Event()
        self.fail_later = fail_later

    def hotkey_uid_map(self, netuid: int):
        self.calls += 1
        if self.calls == 1:
            return 100, {"hk-a": 1}
        self.gate.wait(5)
        if self.fail_later:
            raise ConnectionError("node unreachable")
        return 101, {"hk-a": 1, "hk-b": 2}


def ctx_with(chain: SlowChain):
    settings = types.SimpleNamespace(simulated_chain=False, network="test", netuid=NETUID)
    return types.SimpleNamespace(settings=settings, chain=lambda conn: chain)


@pytest.fixture(autouse=True)
def clean_cache():
    public._uid_cache.clear()
    public._uid_reading.clear()
    yield
    public._uid_cache.clear()
    public._uid_reading.clear()


def make_stale() -> None:
    at, uids = public._uid_cache[KEY]
    public._uid_cache[KEY] = (at - public.UID_CACHE_S - 1, uids)


def wait_for(cond, timeout: float = 3.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return False


def test_a_stale_map_is_served_at_once_while_one_background_read_replaces_it():
    chain = SlowChain()
    ctx = ctx_with(chain)
    assert public.hotkey_uids(ctx, None) == {"hk-a": 1}  # the first read after a start: inline
    make_stale()

    started = time.monotonic()
    assert public.hotkey_uids(ctx, None) == {"hk-a": 1}
    assert public.hotkey_uids(ctx, None) == {"hk-a": 1}  # a second request starts no second read
    assert time.monotonic() - started < 0.5  # neither waited for the slow node
    assert wait_for(lambda: chain.calls == 2)

    chain.gate.set()
    assert wait_for(lambda: public._uid_cache[KEY][1] == {"hk-a": 1, "hk-b": 2})
    assert chain.calls == 2 and not public._uid_reading
    assert public.hotkey_uids(ctx, None) == {"hk-a": 1, "hk-b": 2}  # fresh again: no new read
    assert chain.calls == 2


def test_a_failed_background_read_keeps_the_last_map_and_tries_again_later():
    chain = SlowChain(fail_later=True)
    ctx = ctx_with(chain)
    public.hotkey_uids(ctx, None)
    make_stale()
    chain.gate.set()
    assert public.hotkey_uids(ctx, None) == {"hk-a": 1}
    assert wait_for(lambda: not public._uid_reading and chain.calls == 2)
    assert public._uid_cache[KEY][1] == {"hk-a": 1}
    make_stale()
    public.hotkey_uids(ctx, None)
    assert wait_for(lambda: chain.calls == 3)
