"""Kunci (pin) keypair PKI Meshtastic tiap node supaya Direct Message tidak 'Public Key Mismatch'.

MASALAH
  Meshtastic >= 2.5 mengenkripsi DM dengan keypair X25519 per node. Tiap node menyimpan
  public key node lain di NodeDB. Bila sebuah node di-flash dengan ERASE (firmware_flash.py
  --factory, "Full Erase and Install", factory reset), keypair-nya dibuat ulang -> node lain
  masih memegang public key LAMA -> DM gagal ("Public Key Mismatch", "Unknown Public Key",
  "no channel", PKI_UNKNOWN_PUBKEY). Penyebab kedua: meng-import file config hasil
  `--export-config` ke beberapa board, karena file itu memuat private/public key -> semua
  board berbagi keypair yang sama.

SOLUSI
  Simpan keypair tiap node SEKALI di data/field/keystore.json (gitignored, berisi private key!)
  dan pulihkan setelah setiap flash. Node ID = turunan MAC, tidak berubah setelah flash, jadi
  keypair yang sama selalu kembali ke board yang sama dan peer tidak pernah melihat key baru.
  firmware_flash.py memanggil ini otomatis (backup sebelum flash, restore + verifikasi sesudahnya).

PERINTAH (butuh: pip install meshtastic cryptography)
  python tools/node_keys.py pin   --port COM6 --label gateway   # adopsi/pulihkan/buat key, lalu verifikasi
  python tools/node_keys.py verify --port COM6                  # cocokkan key di board vs keystore
  python tools/node_keys.py show                                # daftar keystore + deteksi key kembar
  python tools/node_keys.py forget-peer --port COM6 --peer '!09d44508'   # hapus entri peer basi di NodeDB
  python tools/node_keys.py strip-config data/field/node_base.yaml       # buang key dari file export config

PERBAIKAN SEKALI JALAN (kondisi sekarang: dua node sudah saling mismatch)
  1. pin di tiap node (key yang ada sekarang diadopsi, atau dibuat baru bila kembar/kosong).
  2. forget-peer di tiap node untuk menghapus peer lama dari NodeDB-nya.
  3. Di app: Nodes -> pilih peer -> "Request user info" (atau restart kedua node) supaya
     NodeInfo (dan public key yang benar) dipertukarkan lagi. Setelah itu DM normal.

UNTESTED di hardware (tidak ada board saat ditulis); logika pin/derive/duplikat sudah diuji
dengan device palsu di tests/test_node_keys.py. `verify` akan memberi tahu bila firmware
tidak menerima key yang ditulis.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _shared import ROOT  # noqa: E402

KEYSTORE = ROOT / "data" / "field" / "keystore.json"


# ----------------------------------------------------------------------------- kripto
def b64(b: bytes) -> str:
    return base64.b64encode(b).decode()


def unb64(s: str) -> bytes:
    return base64.b64decode(s)


def clamp(priv: bytes) -> bytes:
    """Clamp ala Curve25519 (sama dengan yang dilakukan firmware pada private key)."""
    k = bytearray(priv)
    k[0] &= 0xF8
    k[31] = (k[31] & 0x7F) | 0x40
    return bytes(k)


def generate_private() -> bytes:
    return clamp(os.urandom(32))


def derive_public(priv: bytes) -> bytes:
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    pub = X25519PrivateKey.from_private_bytes(priv).public_key()
    return pub.public_bytes(Encoding.Raw, PublicFormat.Raw)


def valid_private(priv: bytes | None) -> bool:
    return bool(priv) and len(priv) == 32 and len(set(priv)) > 1  # bukan kosong / semua byte sama


def fingerprint(pub: bytes | None) -> str:
    return hashlib.sha256(pub).hexdigest()[:12] if pub else "(kosong)"


# ----------------------------------------------------------------------------- keystore
class Keystore:
    def __init__(self, path: Path = KEYSTORE):
        self.path = Path(path)
        self.nodes: dict[str, dict] = {}
        if self.path.exists():
            self.nodes = json.loads(self.path.read_text(encoding="utf-8")).get("nodes", {})

    def get(self, node_id: str) -> dict | None:
        return self.nodes.get(node_id)

    def put(self, node_id: str, label: str | None, priv: bytes, pub: bytes) -> None:
        old = self.nodes.get(node_id, {})
        self.nodes[node_id] = {
            "label": label or old.get("label") or node_id,
            "private_key": b64(priv), "public_key": b64(pub),
            "saved": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        self.save()

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps({"nodes": self.nodes}, indent=2), encoding="utf-8")
        try:
            os.chmod(self.path, 0o600)  # best effort (tidak berarti di Windows)
        except OSError:
            pass

    def duplicates(self) -> list[tuple[str, str]]:
        """Pasangan node ID yang memakai public key sama."""
        seen: dict[str, str] = {}
        dups = []
        for nid, e in self.nodes.items():
            if e["public_key"] in seen:
                dups.append((seen[e["public_key"]], nid))
            else:
                seen[e["public_key"]] = nid
        return dups

    def other_owner_of(self, pub: bytes, node_id: str) -> str | None:
        for nid, e in self.nodes.items():
            if nid != node_id and e["public_key"] == b64(pub):
                return nid
        return None


# ----------------------------------------------------------------------------- logika pin
def pin_node(dev, store: Keystore, label: str | None = None, log=print) -> str:
    """Satu-satunya aturan: keystore adalah sumber kebenaran.

    dev harus punya: read() -> (node_id, priv, pub) dan write(priv, pub) -> None.
    Mengembalikan 'OK' | 'RESTORED' | 'ADOPTED' | 'GENERATED'.
    """
    nid, dev_priv, dev_pub = dev.read()
    entry = store.get(nid)

    if entry:
        priv = unb64(entry["private_key"])
        pub = derive_public(priv)
        if dev_priv == priv and dev_pub == pub:
            log(f"[{nid}] key sudah sesuai keystore (fp {fingerprint(pub)}).")
            return "OK"
        log(f"[{nid}] key di board BEDA dari keystore -> memulihkan key tersimpan (fp {fingerprint(pub)}).")
        dev.write(priv, pub)
        return "RESTORED"

    consistent = valid_private(dev_priv) and dev_pub == derive_public(dev_priv)
    twin = store.other_owner_of(dev_pub, nid) if dev_pub else None
    if consistent and not twin:
        store.put(nid, label, dev_priv, dev_pub)
        log(f"[{nid}] key board diadopsi ke keystore (fp {fingerprint(dev_pub)}).")
        return "ADOPTED"

    why = f"kembar dengan {twin}" if twin else "kosong/tidak valid"
    priv = generate_private()
    pub = derive_public(priv)
    log(f"[{nid}] key board {why} -> membuat keypair baru (fp {fingerprint(pub)}).")
    dev.write(priv, pub)
    store.put(nid, label, priv, pub)
    return "GENERATED"


# ----------------------------------------------------------------------------- I/O board
def _connect(port: str, timeout: float = 45.0):
    """SerialInterface dengan batas waktu (konstruktornya bisa menggantung bila tak ada firmware)."""
    import meshtastic.serial_interface
    box: dict = {}

    def run():
        try:
            box["iface"] = meshtastic.serial_interface.SerialInterface(port)
        except Exception as e:  # noqa: BLE001
            box["err"] = e

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(timeout)
    if "iface" not in box:
        raise RuntimeError(f"tidak bisa terhubung ke {port}: {box.get('err', 'timeout')}")
    return box["iface"]


class DeviceIO:
    """Baca/tulis security.private_key + public_key lewat Meshtastic Python API."""

    def __init__(self, port: str, settle_s: float = 12.0):
        self.port, self.settle_s = port, settle_s

    def read(self):
        iface = _connect(self.port)
        try:
            sec = iface.localNode.localConfig.security
            return f"!{iface.myInfo.my_node_num:08x}", bytes(sec.private_key), bytes(sec.public_key)
        finally:
            iface.close()

    def write(self, priv: bytes, pub: bytes) -> None:
        iface = _connect(self.port)
        try:
            sec = iface.localNode.localConfig.security
            sec.private_key = priv
            sec.public_key = pub          # ditulis eksplisit: tidak bergantung pada derivasi di firmware
            iface.localNode.writeConfig("security")
            time.sleep(2)
        finally:
            iface.close()
        time.sleep(self.settle_s)         # node reboot setelah config security berubah

    def verify(self, store: Keystore, retries: int = 3) -> bool:
        last = None
        for _ in range(retries):
            try:
                nid, priv, pub = self.read()
                e = store.get(nid)
                ok = bool(e) and priv == unb64(e["private_key"]) and pub == derive_public(priv)
                print(f"[{nid}] verifikasi: {'PASS' if ok else 'FAIL'} (fp board {fingerprint(pub)})")
                if ok:
                    return True
                last = nid
            except RuntimeError as err:
                print(f"  menunggu board... ({err})")
            time.sleep(5)
        print(f"FAIL: key di board {last or ''} tidak cocok setelah ditulis. Coba: Settings > Security di app, "
              f"atau flash ulang lalu jalankan pin lagi.")
        return False


# ----------------------------------------------------------------------------- dipakai firmware_flash.py
def backup_before_flash(port: str, label: str | None = None, store: Keystore | None = None) -> bool:
    """Panggil SEBELUM flash. True bila key aman di keystore (atau board baru tanpa firmware)."""
    store = store or Keystore()
    try:
        pin_node(DeviceIO(port), store, label)
        return True
    except Exception as e:  # noqa: BLE001  (board kosong / brick / port salah)
        print(f"PERINGATAN: key tidak bisa dibackup sebelum flash ({e}).\n"
              f"  Bila board ini pernah dipakai, peer akan mismatch -> jalankan forget-peer di peer-nya.")
        return False


def restore_after_flash(port: str, label: str | None = None, wait_s: float = 90.0,
                        store: Keystore | None = None) -> bool:
    """Panggil SESUDAH flash: tunggu board boot, pulihkan key tersimpan (atau buat baru), verifikasi."""
    store = store or Keystore()
    dev = DeviceIO(port)
    deadline, last_err = time.time() + wait_s, None
    while time.time() < deadline:
        try:
            pin_node(dev, store, label)
            return dev.verify(store)
        except Exception as e:  # noqa: BLE001
            last_err = e
            time.sleep(5)
    print(f"FAIL: board tidak merespons setelah flash ({last_err}). Jalankan: "
          f"python tools/node_keys.py pin --port {port}")
    return False


# ----------------------------------------------------------------------------- config export
def sanitize_config_text(text: str) -> tuple[str, int]:
    """Buang baris privateKey/publicKey dari YAML hasil --export-config (cegah key kembar saat --configure)."""
    pat = re.compile(r"^\s*(privateKey|publicKey|private_key|public_key)\s*:", re.IGNORECASE)
    kept, removed = [], 0
    for line in text.splitlines():
        if pat.match(line):
            removed += 1
        else:
            kept.append(line)
    return "\n".join(kept) + "\n", removed


# ----------------------------------------------------------------------------- CLI
def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("pin", "verify", "forget-peer"):
        p = sub.add_parser(name)
        p.add_argument("--port", required=True)
        if name == "pin":
            p.add_argument("--label", help="nama node, mis. gateway / buoy")
        if name == "forget-peer":
            p.add_argument("--peer", required=True, help="node ID peer, mis. '!09d44508'")
    sub.add_parser("show")
    sc = sub.add_parser("strip-config")
    sc.add_argument("yaml")
    sc.add_argument("--out")
    a = ap.parse_args()

    store = Keystore()
    if a.cmd == "pin":
        dev = DeviceIO(a.port)
        pin_node(dev, store, a.label)
        sys.exit(0 if dev.verify(store) else 1)
    elif a.cmd == "verify":
        sys.exit(0 if DeviceIO(a.port).verify(store, retries=1) else 1)
    elif a.cmd == "show":
        if not store.nodes:
            print("Keystore kosong. Jalankan: pin --port COMx --label nama")
        for nid, e in store.nodes.items():
            print(f"{nid}  {e['label']:<12} fp {fingerprint(unb64(e['public_key']))}  saved {e['saved']}")
        for x, y in store.duplicates():
            print(f"!! KEY KEMBAR: {x} dan {y} -> jalankan pin pada salah satunya setelah menghapus entrinya")
    elif a.cmd == "forget-peer":
        subprocess.run([sys.executable, "-m", "meshtastic", "--port", a.port, "--remove-node", a.peer], check=True)
        print(f"{a.peer} dihapus dari NodeDB board di {a.port}. Lanjut: Request user info di app / restart peer.")
    elif a.cmd == "strip-config":
        src = Path(a.yaml)
        new, n = sanitize_config_text(src.read_text(encoding="utf-8"))
        out = Path(a.out) if a.out else src.with_name(src.stem + "_nokeys" + src.suffix)
        out.write_text(new, encoding="utf-8")
        print(f"{n} baris key dibuang -> {out}")


if __name__ == "__main__":
    main()
