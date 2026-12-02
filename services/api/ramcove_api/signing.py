"""Service signing for admissions, reports and weight results (sr25519 via substrate-interface).

Demo/local modes derive a deterministic *demo* key that is published in this repository and has no
value on any network. Network mode signs with the operator's key from ``RAMCOVE_SIGNER_KEY_FILE`` (made with
``ramcove-ctl signer-new``); without one the API does not start, so no record is ever signed with a demo key
on a network.
"""

from __future__ import annotations

import os
import stat
from functools import lru_cache
from pathlib import Path
from typing import Any

from ramcove_protocol.canonical import signing_payload
from substrateinterface import Keypair

from .config import ConfigError, Settings

DEMO_SERVICE_URI = "//RamCoveDemoIntakeService"


@lru_cache(maxsize=4)
def _demo_keypair(uri: str) -> Keypair:
    return Keypair.create_from_uri(uri)


def new_signer_key(path: Path) -> str:
    """Write a fresh signing key (a 32-byte sr25519 seed, hex) readable by its owner only; never overwrite.
    Returns the public address, which validators pin."""
    seed = "0x" + os.urandom(32).hex()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(seed + "\n")
    return Keypair.create_from_seed(seed).ss58_address


def load_signer_key(path: Path) -> Keypair:
    try:
        mode = path.stat().st_mode
    except OSError as e:
        raise ConfigError(f"signing key file {path} cannot be read: {e}") from e
    if mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise ConfigError(f"signing key file {path} is readable by others; chmod 600 it")
    seed = path.read_text().strip()
    if not (seed.startswith("0x") and len(seed) == 66):
        raise ConfigError(f"signing key file {path} must hold one 32-byte hex seed (0x…)")
    return Keypair.create_from_seed(seed)


class ServiceSigner:
    def __init__(self, settings: Settings) -> None:
        self.network = settings.network
        if settings.simulated_chain:
            self._kp = _demo_keypair(DEMO_SERVICE_URI)
            self.demo = True
            return
        if settings.signer_key_file is None:
            raise ConfigError(
                "network mode needs RAMCOVE_SIGNER_KEY_FILE: the operator's signing key "
                "(make one with `ramcove-ctl signer-new <path>`)"
            )
        self._kp = load_signer_key(settings.signer_key_file)
        self.demo = False

    @property
    def address(self) -> str:
        return self._kp.ss58_address

    def sign(self, record_type: str, body: dict[str, Any]) -> str:
        return "0x" + self._kp.sign(signing_payload(record_type, self.network, body)).hex()


def verify_sr25519(address: str, message: bytes, signature: bytes) -> bool:
    try:
        return bool(Keypair(ss58_address=address).verify(message, signature))
    except (ValueError, TypeError):
        return False
