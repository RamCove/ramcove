"""Sign with a Bittensor wallet hotkey: the file ``btcli`` writes at ``<wallet path>/<wallet>/hotkeys/<hotkey>``.

Only the hotkey is read. The coldkey is never needed to submit: registration and stake are done with
``btcli``, and RamCove asks the hotkey to sign the artifact and the sign-in message, nothing else.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from substrateinterface import Keypair

DEFAULT_WALLET_PATH = "~/.bittensor/wallets"


class WalletError(ValueError):
    pass


def hotkey_file(wallet: str, hotkey: str, wallet_path: str | None = None) -> Path:
    base = Path(wallet_path or os.environ.get("BT_WALLET_PATH") or DEFAULT_WALLET_PATH).expanduser()
    return base / wallet / "hotkeys" / hotkey


def load_hotkey(wallet: str, hotkey: str, wallet_path: str | None = None) -> Keypair:
    path = hotkey_file(wallet, hotkey, wallet_path)
    try:
        raw = path.read_text()
    except OSError as e:
        raise WalletError(f"no hotkey file at {path}: {e.strerror}") from e
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        raise WalletError(f"{path} is not a plain hotkey file (encrypted hotkeys are not supported)") from e
    if data.get("secretSeed"):
        kp = Keypair.create_from_seed(data["secretSeed"])
    elif data.get("secretPhrase"):
        kp = Keypair.create_from_mnemonic(data["secretPhrase"])
    else:
        raise WalletError(f"{path} holds no secret seed or phrase")
    if data.get("ss58Address") and data["ss58Address"] != kp.ss58_address:
        raise WalletError(f"{path} names {data['ss58Address']} but its seed signs as {kp.ss58_address}")
    return kp
