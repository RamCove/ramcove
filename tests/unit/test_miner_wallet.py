"""The miner tool signs with the hotkey file btcli writes; the coldkey is never read."""

import json

import pytest
from ramcove_miner.wallet import WalletError, load_hotkey
from substrateinterface import Keypair


def write_hotkey(base, wallet="w", hotkey="h", **override):
    phrase = Keypair.generate_mnemonic()
    kp = Keypair.create_from_mnemonic(phrase)
    data = {
        "accountId": "0x" + kp.public_key.hex(),
        "publicKey": "0x" + kp.public_key.hex(),
        "secretPhrase": phrase,
        "secretSeed": "0x" + bytes(kp.seed_hex).hex() if isinstance(kp.seed_hex, bytes) else kp.seed_hex,
        "ss58Address": kp.ss58_address,
        **override,
    }
    path = base / wallet / "hotkeys" / hotkey
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(data))
    return kp


def test_the_hotkey_file_signs_as_its_own_address(tmp_path):
    kp = write_hotkey(tmp_path)
    loaded = load_hotkey("w", "h", str(tmp_path))
    assert loaded.ss58_address == kp.ss58_address
    assert kp.verify(b"x", loaded.sign(b"x"))


def test_a_phrase_alone_is_enough(tmp_path):
    kp = write_hotkey(tmp_path, secretSeed=None)
    assert load_hotkey("w", "h", str(tmp_path)).ss58_address == kp.ss58_address


def test_a_file_whose_seed_signs_as_another_address_is_refused(tmp_path):
    write_hotkey(tmp_path, ss58Address=Keypair.create_from_uri("//Someone").ss58_address)
    with pytest.raises(WalletError, match="signs as"):
        load_hotkey("w", "h", str(tmp_path))


def test_missing_and_encrypted_files_say_what_is_wrong(tmp_path):
    with pytest.raises(WalletError, match="no hotkey file"):
        load_hotkey("nope", "h", str(tmp_path))
    path = tmp_path / "w" / "hotkeys" / "h"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"$NACL\x00encrypted")
    with pytest.raises(WalletError, match="encrypted"):
        load_hotkey("w", "h", str(tmp_path))
