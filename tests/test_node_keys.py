import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import node_keys as nk  # noqa: E402


class FakeDevice:
    """Meniru board: read()/write(); wipe() = flash dengan erase (keypair dibuat ulang)."""

    def __init__(self, node_id, priv=None):
        self.node_id = node_id
        self.priv = priv if priv is not None else nk.generate_private()
        self.pub = nk.derive_public(self.priv) if self.priv else b""
        self.writes = 0

    def read(self):
        return self.node_id, self.priv, self.pub

    def write(self, priv, pub):
        self.priv, self.pub = priv, pub
        self.writes += 1

    def wipe(self, empty=False):
        self.priv = b"" if empty else nk.generate_private()
        self.pub = b"" if empty else nk.derive_public(self.priv)


def test_derive_public_matches_rfc7748_vector():
    priv = bytes.fromhex("77076d0a7318a57d3c16c17251b26645df4c2f87ebc0992ab177fba51db92c2a")
    pub = bytes.fromhex("8520f0098930a754748b7ddcb43ef75a0dbf3a0d26381af4eba4a98eaa9b4e6a")
    assert nk.derive_public(priv) == pub


def test_generate_private_is_clamped_and_valid():
    k = nk.generate_private()
    assert len(k) == 32 and k[0] & 7 == 0 and k[31] & 0x80 == 0 and k[31] & 0x40 == 0x40
    assert nk.valid_private(k)
    assert not nk.valid_private(b"\x00" * 32) and not nk.valid_private(b"") and not nk.valid_private(b"\x07" * 32)


def test_first_pin_adopts_existing_key(tmp_path):
    store = nk.Keystore(tmp_path / "ks.json")
    dev = FakeDevice("!09d44508")
    before = dev.pub
    assert nk.pin_node(dev, store, "buoy", log=lambda *_: None) == "ADOPTED"
    assert dev.writes == 0 and dev.pub == before            # board tidak diubah
    assert nk.Keystore(tmp_path / "ks.json").get("!09d44508")["label"] == "buoy"   # tersimpan ke disk


def test_flash_with_erase_does_not_change_public_key(tmp_path):
    """Skenario inti: erase -> key baru di board -> pin memulihkan key lama -> peer tidak mismatch."""
    store = nk.Keystore(tmp_path / "ks.json")
    gw, buoy = FakeDevice("!09d3ef1c"), FakeDevice("!09d44508")
    for d, lbl in ((gw, "gateway"), (buoy, "buoy")):
        nk.pin_node(d, store, lbl, log=lambda *_: None)
    peer_cache = {"gateway": gw.pub, "buoy": buoy.pub}      # yang disimpan peer di NodeDB-nya

    buoy.wipe()                                             # firmware_flash.py --factory
    assert buoy.pub != peer_cache["buoy"]                   # tanpa fix: mismatch
    assert nk.pin_node(buoy, store, log=lambda *_: None) == "RESTORED"
    assert buoy.pub == peer_cache["buoy"]                   # dengan fix: sama seperti di cache peer
    assert nk.pin_node(buoy, store, log=lambda *_: None) == "OK"

    gw.wipe(empty=True)                                     # region belum di-set -> key kosong
    assert nk.pin_node(gw, store, log=lambda *_: None) == "RESTORED"
    assert gw.pub == peer_cache["gateway"]


def test_duplicate_key_from_config_import_gets_regenerated(tmp_path):
    store = nk.Keystore(tmp_path / "ks.json")
    a = FakeDevice("!aaaaaaaa")
    nk.pin_node(a, store, "a", log=lambda *_: None)
    b = FakeDevice("!bbbbbbbb", priv=a.priv)                # --configure memakai yaml berisi key a
    assert nk.pin_node(b, store, "b", log=lambda *_: None) == "GENERATED"
    assert b.pub != a.pub and not store.duplicates()


def test_keystore_detects_duplicates(tmp_path):
    store = nk.Keystore(tmp_path / "ks.json")
    k = nk.generate_private()
    store.put("!1", "x", k, nk.derive_public(k))
    store.put("!2", "y", k, nk.derive_public(k))
    assert store.duplicates() == [("!1", "!2")]


def test_empty_board_without_keystore_entry_generates(tmp_path):
    store = nk.Keystore(tmp_path / "ks.json")
    dev = FakeDevice("!cccccccc")
    dev.wipe(empty=True)
    assert nk.pin_node(dev, store, log=lambda *_: None) == "GENERATED"
    assert nk.valid_private(dev.priv) and dev.pub == nk.derive_public(dev.priv)


def test_sanitize_config_removes_only_keys():
    yaml = "owner: X\nsecurity:\n  privateKey: base64:AAAA\n  publicKey: base64:BBBB\n  adminKey:\n  - base64:CCCC\nlora:\n  region: MY_919\n"
    out, n = nk.sanitize_config_text(yaml)
    assert n == 2 and "privateKey" not in out and "publicKey" not in out
    assert "adminKey" in out and "region: MY_919" in out


def test_keystore_file_is_private_on_posix(tmp_path):
    if os.name != "posix":
        return
    store = nk.Keystore(tmp_path / "ks.json")
    k = nk.generate_private()
    store.put("!1", "x", k, nk.derive_public(k))
    assert (tmp_path / "ks.json").stat().st_mode & 0o077 == 0
