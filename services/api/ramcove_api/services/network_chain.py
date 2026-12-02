"""Network mode: the chain facts the API needs, read from a Bittensor network. Nothing here writes to a chain.

One reader per process, shared by the request threads behind a lock (a substrate websocket is not
thread-safe). A dropped connection is reopened once; a chain that still cannot be read is a 503 for the
caller, never a silent default. Subnet reads are kept for the finalized block they came from, so the
controller's two-second tick costs one head query rather than a scan of the subnet.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any

from ramcove_chain.network import NetworkIdentity, NetworkMismatch
from ramcove_chain.substrate_reader import SubstrateReader
from ramcove_chain.types import FinalizedHead

from .context import ServiceError

OPERATOR_HOTKEY_TTL_S = 600  # the subnet owner hotkey changes rarely; re-read every ten minutes


class NetworkChain:
    simulated = False

    def __init__(
        self,
        endpoint: str,
        identity: NetworkIdentity,
        reader_factory: Callable[[str, NetworkIdentity], Any] = SubstrateReader,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not endpoint:
            raise ServiceError("chain_unavailable", f"no endpoint is configured for {identity.name}", 503)
        self.network = identity.name
        self._endpoint, self._identity, self._factory, self._clock = endpoint, identity, reader_factory, clock
        self._reader: Any = None
        self._lock = threading.Lock()
        self._genesis: str | None = None
        self._per_head: dict[tuple[str, int], tuple[int, Any]] = {}
        self._operator: dict[int, tuple[float, str]] = {}

    def _call(self, fn: Callable[[Any], Any]) -> Any:
        with self._lock:
            for attempt in (1, 2):
                try:
                    if self._reader is None:
                        self._reader = self._factory(self._endpoint, self._identity)
                    return fn(self._reader)
                except NetworkMismatch as e:
                    self._reader = None
                    raise ServiceError("chain_mismatch", str(e), 503) from e
                except Exception as e:  # noqa: BLE001 - any transport failure: reconnect once, then report
                    self._reader = None
                    if attempt == 2:
                        raise ServiceError(
                            "chain_unavailable",
                            f"the {self.network} chain could not be read: {str(e)[:160]}",
                            503,
                        ) from e
        raise AssertionError("unreachable")

    def genesis_hash(self) -> str:
        if self._genesis is None:
            self._genesis = self._call(lambda r: r.genesis_hash())
        return self._genesis

    def finalized_head(self) -> FinalizedHead:
        return self._call(lambda r: r.finalized_head())

    def block_hash(self, number: int) -> str | None:
        return self._call(lambda r: r.block_hash(number))

    def extrinsics(self, block_number: int) -> list:
        return self._call(lambda r: r.extrinsics(block_number))

    def _at_head(self, kind: str, netuid: int, read: Callable[[Any], tuple[int, Any]]) -> tuple[int, Any]:
        head = self.finalized_head().number
        cached = self._per_head.get((kind, netuid))
        if cached and cached[0] >= head:
            return cached
        fresh = self._call(read)
        self._per_head[(kind, netuid)] = fresh
        return fresh

    def hotkey_uid_map(self, netuid: int) -> tuple[int, dict[str, int]]:
        return self._at_head("uids", netuid, lambda r: r.hotkey_uid_map(netuid))

    def validator_permit_hotkeys(self, netuid: int) -> tuple[int, set[str]]:
        return self._at_head("permits", netuid, lambda r: r.validator_permit_hotkeys(netuid))

    def subnet_operator_hotkey(self, netuid: int) -> str:
        cached = self._operator.get(netuid)
        if cached and cached[0] > self._clock():
            return cached[1]
        hotkey = self._call(lambda r: r.subnet_operator_hotkey(netuid))
        self._operator[netuid] = (self._clock() + OPERATOR_HOTKEY_TTL_S, hotkey)
        return hotkey
