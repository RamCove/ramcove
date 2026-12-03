"""Network mode: a validator hotkey from a Bittensor wallet, and weights submitted on the real chain.

When the subnet runs commit-reveal, the validator commits a salted hash of its weights
(``SubtensorModule.commit_weights``) and reveals the same weights in the reveal epoch
(``reveal_weights``). The salt and weights wait on disk between the two, so a restart can still reveal them.
Otherwise it calls ``set_weights`` directly.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from substrateinterface import Keypair
from substrateinterface.exceptions import SubstrateRequestException

# Public RPC endpoints; the chain identity (genesis hash) is checked before any use.
DEFAULT_ENDPOINTS = {
    "test": "wss://test.finney.opentensor.ai:443",
    "finney": "wss://entrypoint-finney.opentensor.ai:443",
}
SALT_WORDS = 8


class NetworkError(RuntimeError):
    pass


def load_wallet_hotkey(wallet: str, hotkey: str, root: Path | None = None) -> Keypair:
    """The hotkey of a Bittensor wallet (``~/.bittensor/wallets/<wallet>/hotkeys/<hotkey>``)."""
    path = (root or Path.home() / ".bittensor" / "wallets") / wallet / "hotkeys" / hotkey
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        raise NetworkError(f"no hotkey file at {path}") from None
    except ValueError:
        raise NetworkError(
            f"the hotkey file {path} is not readable JSON (an encrypted hotkey is not supported)"
        ) from None
    if data.get("secretSeed"):
        kp = Keypair.create_from_seed(data["secretSeed"])
    elif data.get("secretPhrase"):
        kp = Keypair.create_from_mnemonic(data["secretPhrase"])
    else:
        raise NetworkError(f"the hotkey file {path} holds no secret seed or phrase")
    if data.get("ss58Address") and data["ss58Address"] != kp.ss58_address:
        raise NetworkError(f"the hotkey file {path} does not match its own address")
    return kp


def _compact(n: int) -> bytes:
    if n < 1 << 6:
        return bytes([n << 2])
    if n < 1 << 14:
        return ((n << 2) | 1).to_bytes(2, "little")
    if n < 1 << 30:
        return ((n << 2) | 2).to_bytes(4, "little")
    raise ValueError("vector too long")


def _u16_vec(values: list[int]) -> bytes:
    return _compact(len(values)) + b"".join(int(v).to_bytes(2, "little") for v in values)


def commit_hash(
    public_key: bytes, netuid: int, uids: list[int], values: list[int], salt: list[int], version_key: int
) -> str:
    """The chain's commit hash: blake2-256 of the SCALE encoding of
    (hotkey, netuid, uids, values, salt, version_key), as ``get_commit_hash`` computes it."""
    encoded = (
        bytes(public_key)
        + int(netuid).to_bytes(2, "little")
        + _u16_vec(uids)
        + _u16_vec(values)
        + _u16_vec(salt)
        + int(version_key).to_bytes(8, "little")
    )
    return "0x" + hashlib.blake2b(encoded, digest_size=32).hexdigest()


# subtensor's CustomTransactionError, in declaration order (common/src/transaction_error.rs)
_TX_ERRORS = [
    "ColdkeyInSwapSchedule",
    "StakeAmountTooLow",
    "BalanceTooLow",
    "SubnetNotExists",
    "HotkeyAccountDoesntExist",
    "NotEnoughStakeToWithdraw",
    "RateLimitExceeded",
    "InsufficientLiquidity",
    "SlippageTooHigh",
    "TransferDisallowed",
    "HotKeyNotRegisteredInNetwork",
    "InvalidIpAddress",
    "ServingRateLimitExceeded",
    "InvalidPort",
    "BadRequest",
    "ZeroMaxAmount",
    "InvalidRevealRound",
    "CommitNotFound",
    "CommitBlockNotInRevealRange",
    "InputLengthsUnequal",
    "UidNotFound",
]


def _refusal(e: SubstrateRequestException) -> str:
    detail = e.args[0] if e.args else e
    data = detail.get("data") if isinstance(detail, dict) else None
    if isinstance(data, str) and data.startswith("Custom error: "):
        try:
            return _TX_ERRORS[int(data.removeprefix("Custom error: "))]
        except (ValueError, IndexError):
            pass
    return str(data or detail)


@dataclass
class PendingReveal:
    commit_hash: str
    uids: list[int]
    values: list[int]
    salt: list[int]
    version_key: int
    block: int


class NetworkSubmitter:
    """Submits weights on the real chain, signed by the validator's hotkey."""

    def __init__(self, substrate: Any, keypair: Keypair, netuid: int, pending_path: Path) -> None:
        self.s, self.keypair, self.netuid = substrate, keypair, netuid
        self.hotkey = keypair.ss58_address
        self.pending_path = pending_path
        self.pending: list[PendingReveal] = self._load()

    # ------------------------------------------------------------------ disk
    def _load(self) -> list[PendingReveal]:
        try:
            return [PendingReveal(**d) for d in json.loads(self.pending_path.read_text())]
        except (FileNotFoundError, ValueError, TypeError):
            return []

    def _save(self) -> None:
        self.pending_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.pending_path.with_suffix(".tmp")
        tmp.write_text(json.dumps([asdict(p) for p in self.pending]))
        os.chmod(tmp, 0o600)
        tmp.replace(self.pending_path)

    # ----------------------------------------------------------------- chain
    def _query(self, name: str, params: list) -> Any:
        return self.s.query("SubtensorModule", name, params).value

    def _call(self, function: str, params: dict) -> tuple[bool, int | None, str | None]:
        call = self.s.compose_call("SubtensorModule", function, params)
        ext = self.s.create_signed_extrinsic(call=call, keypair=self.keypair)
        try:
            receipt = self.s.submit_extrinsic(ext, wait_for_inclusion=True)
        except SubstrateRequestException as e:
            # refused before inclusion, e.g. a rate limit: reported, and tried again on a later cycle
            return False, None, _refusal(e)
        if receipt.is_success:
            return True, int(self.s.get_block_number(receipt.block_hash)), None
        err = receipt.error_message
        name = err.get("name") if isinstance(err, dict) else None
        return False, None, str(name or err)

    def commit_reveal_enabled(self) -> bool:
        return bool(self._query("CommitRevealWeightsEnabled", [self.netuid]))

    # ---------------------------------------------------------------- submit
    def submit(self, uids: list[int], weights: list[int], version_key: int, document_hash: str) -> dict:
        if not self.commit_reveal_enabled():
            ok, block, err = self._call(
                "set_weights",
                {"netuid": self.netuid, "dests": uids, "weights": weights, "version_key": version_key},
            )
            return {"ok": ok, "block_number": block, "error": err, "mode": "set_weights"}
        salt = [secrets.randbelow(1 << 16) for _ in range(SALT_WORDS)]
        h = commit_hash(self.keypair.public_key, self.netuid, uids, weights, salt, version_key)
        ok, block, err = self._call("commit_weights", {"netuid": self.netuid, "commit_hash": h})
        if not ok:
            return {"ok": False, "error": err, "mode": "commit"}
        self.pending.append(PendingReveal(h, list(uids), list(weights), salt, int(version_key), int(block)))
        self._save()
        return {"ok": True, "block_number": block, "mode": "commit", "commit_hash": h}

    def _commit_epochs(self) -> dict[str, int]:
        """This hotkey's unrevealed commits on the subnet: hash -> the epoch it was committed in."""
        rows = self._query("WeightCommits", [self.netuid, self.hotkey]) or []
        return {str(r[0]): int(r[1]) for r in rows}

    def reveal_due(self) -> list[str]:
        """Reveal every pending commit whose reveal epoch has come; drop those the chain no longer holds."""
        if not self.pending:
            return []
        notes: list[str] = []
        epochs = self._commit_epochs()
        epoch = int(self._query("SubnetEpochIndex", [self.netuid]))
        period = int(self._query("RevealPeriodEpochs", [self.netuid]))
        keep: list[PendingReveal] = []
        for p in self.pending:
            committed = epochs.get(p.commit_hash)
            if committed is None:
                notes.append(f"commit {p.commit_hash[:10]} is no longer on chain (revealed or expired)")
                continue
            if epoch < committed + period:
                keep.append(p)
                continue
            if epoch > committed + period:
                notes.append(f"commit {p.commit_hash[:10]} expired before it could be revealed")
                continue
            ok, block, err = self._call(
                "reveal_weights",
                {
                    "netuid": self.netuid,
                    "uids": p.uids,
                    "values": p.values,
                    "salt": p.salt,
                    "version_key": p.version_key,
                },
            )
            if ok:
                notes.append(f"revealed commit {p.commit_hash[:10]} at block {block}")
            elif err and "TooEarly" in err:
                keep.append(p)
            else:
                notes.append(f"reveal of {p.commit_hash[:10]} refused: {err}")
        if keep != self.pending:
            self.pending = keep
            self._save()
        return notes
