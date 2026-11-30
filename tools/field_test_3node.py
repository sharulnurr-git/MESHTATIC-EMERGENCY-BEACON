"""Uji lapangan 3 NODE: Client (buoy + HP) -> Repeater (buoy relay) -> Base/Gateway (laptop).

Memakai ulang seluruh mesin tools/field_test_pinger.py (perintah chat, RTT satu jam, PDR, export)
dan menambah tiga hal yang baru muncul saat ada relay:

    1. JALUR paket     kolom via/relay : 'direct' atau 'via <nama repeater>' (dari hopStart-hopLimit
                       dan field relayNode firmware). Dari sini terlihat kapan paket client sudah
                       tidak sampai langsung ke base dan harus lewat repeater.
    2. ACK per hop     ACK dari relay (implisit) TIDAK dianggap selesai. rtt_hop1_ms = waktu sampai
                       repeater meneruskan paket; rtt_ms hanya terisi bila ACK dari client (ujung)
                       tiba. Bila hanya ACK relay yang datang -> ack = RELAY_ONLY (paket sampai
                       repeater tapi tidak terkonfirmasi sampai client).
    3. SNR tiap hop    perintah chat 'tr' (atau CLI 'trace') = traceroute gateway -> client. Hasilnya
                       SNR tiap link ke dua arah, termasuk link client -> repeater yang TIDAK bisa
                       dilihat gateway dari RSSI/SNR paket biasa.

TOPOLOGI
    HP + Client  <---LoRa--->  Repeater (ROUTER)  <---LoRa--->  Base/Gateway + laptop (USB)
    (bergerak)                 (diam, di tengah)                 (diam, program ini jalan di sini)

    Repeater tidak perlu program apa pun (cukup role ROUTER, region/preset/slot/PSK sama).

LANGKAH UJI YANG DISARANKAN (dua sesi, titik jarak sama, bandingkan)
    A. 'direct'  repeater DIMATIKAN   -> baseline: dari jarak berapa PDR jatuh (cocok dgn hasil 2 node).
    B. 'relay'   repeater DIHIDUPKAN di tengah -> PDR di jarak > jangkauan langsung harus naik,
                 via = 'via <repeater>', hops = 1.

    python tools/field_test_3node.py nodes  --port COM6 --repeater KT31=!09d3bf28
    python tools/field_test_3node.py serve  --port COM6 --session direct --repeater KT31=!09d3bf28
    python tools/field_test_3node.py serve  --port COM6 --session relay  --repeater KT31=!09d3bf28
    python tools/field_test_3node.py export --session relay
    python tools/analyze_3node.py data/field/pingtest_3n_direct.csv data/field/pingtest_3n_relay.csv --plot

PERINTAH CHAT dari HP (sama dengan 2 node, ditambah 'tr')
    pt 500 [n]    mulai titik 500 m        ping | p | teks bebas = satu ping manual
    burst 100 8   gateway kirim 100 probe tiap 8 s (3 node: pakai >= 8 s, RTT 2 hop lebih panjang)
    tr            traceroute ke HP/client -> balasan: TR 500m ef1c>bf28>4508 6.8/5.5 | 4508>bf28>ef1c 6.0/7.2
    end 100       tutup titik (100 = jumlah ping yang benar-benar dikirim)       stat | help

    Ringkasan akhir titik ditambah 'relN/M' = N dari M paket sampai lewat repeater.

APA YANG DIUKUR (dan batasnya)
    RSSI/SNR di CSV = hop TERAKHIR yang diterima gateway. Bila via = repeater, itu link repeater->base,
    BUKAN client->repeater. Link client->repeater: pakai 'tr' (snr_back pertama), atau jalankan
    tools/meshtastic_logger.py di port node repeater (laptop kedua / port kedua).
    RTT (ms)  = gateway kirim DM want_ack ke client, hitung sampai ACK client kembali (round trip 2 arah,
                termasuk jeda rebroadcast repeater). Satu jam laptop -> tidak perlu sinkron jam.
    PDR       = sama seperti 2 node (manual: diterima/dikirim; burst: di-ACK ujung / dikirim).

ASUMSI yang HARUS dicek di hardware (UNTESTED; logika dites dengan node palsu di tests/test_pinger_3node.py)
    - ACK implisit = paket ROUTING_APP dengan 'from' bukan node target (sama seperti pinger 2 node).
    - field 'relayNode' ada di paket (firmware 2.7.x + library meshtastic python terbaru). Bila tidak
      ada, via jatuh ke '1 hop' / '2 hop' berdasarkan hopStart-hopLimit saja.
    - relayNode hanya 1 byte (byte terakhir ID node): dua node dengan byte akhir sama akan tertukar.
    - DM lewat relay butuh public key kedua ujung (PKI). Bila ack = PKI_*: tools/node_keys.py pin,
      atau pakai --reply channel (tanpa RTT).
Butuh: pip install meshtastic pypubsub pandas openpyxl
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _shared import ROOT  # noqa: E402
import field_test_pinger as fp  # noqa: E402
import pingstats as ps  # noqa: E402
from field_test_pinger import PingTest, _channel, _f, _hops, _same_point, parse_command  # noqa: E402

HELP3 = "pt <m> [n] | ping | burst <n> [s] | tr | end [sent] | stat"
EXTRA_FIELDS = ["via", "relay", "rtt_hop1_ms"]
ROW_FIELDS_3N = ps.ROW_FIELDS + EXTRA_FIELDS
TRACE_FIELDS = ["time", "point_m", "target", "path_fwd", "snr_fwd_db", "path_back", "snr_back_db", "note"]
TR_WORDS = ("tr", "trace", "route")


# ---------------------------------------------------------------------- fungsi murni (mudah dites)
def parse_repeaters(items) -> dict[int, str]:
    """['KT31=!09d3bf28', '!09d3bf28'] -> {0x09d3bf28: 'KT31'}  (tanpa label -> 'REP')."""
    out: dict[int, str] = {}
    for it in items or []:
        label, sep, nid = it.partition("=")
        if not sep:
            label, nid = "", it
        num = PingTest._num(nid.strip())
        if num is None:
            raise ValueError(f"ID node salah: {it!r} (contoh: KT31=!09d3bf28)")
        out[num] = label.strip() or "REP"
    return out


def classify_path(packet: dict, low_names: dict[int, str] | None = None) -> tuple[str, str]:
    """Jalur hop terakhir paket yang diterima gateway -> (via, relay_hex).

    via: 'direct' | 'via <nama>' | 'via xx' (byte relay tak dikenal) | '<n> hop' | '?'
    """
    low_names = low_names or {}
    hops = _hops(packet)
    relay = packet.get("relayNode")
    frm = packet.get("from")
    relay_hex = f"0x{relay & 0xFF:02x}" if isinstance(relay, int) else ""
    if hops == 0:
        return "direct", relay_hex
    if isinstance(relay, int):
        low = relay & 0xFF
        if hops == "" and isinstance(frm, int) and low == (frm & 0xFF):
            return "direct", relay_hex                 # hopStart tak ada, tapi relay = pengirim asli
        return f"via {low_names.get(low, f'{low:02x}')}", relay_hex
    return (f"{hops} hop" if hops != "" else "?"), relay_hex


def parse_traceroute(d: dict | None, src: int, dst: int) -> dict:
    """RouteDiscovery (dict dari protobuf) -> rantai node + SNR dB tiap link (x4 di kabel, -128 = tak ada).

    fwd  = src -> dst (arah permintaan)   snr_fwd[i]  = SNR penerima link i
    back = dst -> src (arah balasan)      snr_back[0] = SNR link client -> repeater bila src=gateway.
    """
    d = d or {}

    def snrs(v):
        return [None if x is None or x == -128 else x / 4.0 for x in (v or [])]

    return {"fwd": [src, *d.get("route", []), dst], "snr_fwd": snrs(d.get("snrTowards")),
            "back": [dst, *d.get("routeBack", []), src], "snr_back": snrs(d.get("snrBack"))}


def route_dict(packet: dict) -> dict:
    """Ambil RouteDiscovery dari paket respons (sudah di-decode library, atau dari payload mentah)."""
    dec = packet.get("decoded") or {}
    if isinstance(dec.get("traceroute"), dict):
        return dec["traceroute"]
    from google.protobuf.json_format import MessageToDict
    from meshtastic import mesh_pb2
    rd = mesh_pb2.RouteDiscovery()
    rd.ParseFromString(dec.get("payload", b""))
    return MessageToDict(rd)


def fmt_snr(v) -> str:
    return "/".join("-" if x is None else f"{x:.1f}" for x in v) or "-"


# ---------------------------------------------------------------------- penguji 3 node
class PingTest3(PingTest):
    """PingTest + jalur (via), ACK relay vs ACK ujung, dan traceroute. File: pingtest_3n_<sesi>.csv."""

    def __init__(self, iface, session: str, repeaters: dict[int, str] | None = None, **kw):
        self.repeaters = dict(repeaters or {})                       # {node_num: label}
        self._low = {n & 0xFF: lab for n, lab in self.repeaters.items()}
        super().__init__(iface, f"3n_{session}", **kw)
        self.trace_csv = self.out_dir / f"traceroute_{session}.csv"

    # -------- simpan (kolom ditambah via/relay/rtt_hop1_ms)
    def _save(self) -> None:
        self.csv.parent.mkdir(parents=True, exist_ok=True)
        with self.csv.open("w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=ROW_FIELDS_3N, extrasaction="ignore")
            w.writeheader()
            for r in self.rows:
                w.writerow({k: r.get(k, "") for k in ROW_FIELDS_3N})
        self.sent_path.write_text(json.dumps(self.sent, indent=1))

    def _name(self, num: int) -> str:
        return self.repeaters.get(num) or f"{num & 0xFFFF:04x}"

    def via_share(self, pt, mode="manual") -> tuple[int, int]:
        """(jumlah paket ber-jalur, jumlah yang lewat relay) pada titik ini."""
        vias = [str(r.get("via", "")) for r in self._point_rows(pt, mode)]
        vias = [v for v in vias if v not in ("", "?")]
        return len(vias), sum(1 for v in vias if v != "direct")

    # -------- terima teks dari HP
    def _handle_text(self, packet, dec):
        frm = packet.get("fromId")
        if not frm or frm == self.my_id:
            return
        key = (frm, packet.get("id"))
        if key in self.seen:                      # retransmisi / duplikat flooding (bisa 2 jalur sekarang)
            return
        self.seen.add(key)
        text = (dec.get("text") or "").strip()
        ch = _channel(packet)
        if text.lower().lstrip("/#!") in TR_WORDS:
            threading.Thread(target=self.traceroute, args=(frm, ch), daemon=True).start()
            return
        cmd, args = parse_command(text)
        if cmd == "pt":
            self.set_point(args[0], args[1])
            self._reply(f"OK titik {args[0]:g}m target {self.point_n} ping. {HELP3}", frm, ch)
        elif cmd == "end":
            self.end_point(args[0], reply_to=(frm, ch))
        elif cmd == "stat":
            self._send_summary(frm, ch)
        elif cmd == "help":
            self._reply(HELP3, frm, ch)
        elif cmd == "burst":
            if self.point_m is None:
                self._reply("Set titik dulu: pt <meter>", frm, ch)
                return
            threading.Thread(target=self.burst, args=(frm, args[0], args[1], ch), daemon=True).start()
        else:
            self._ping(packet, text, frm, ch)

    def _ping(self, packet, text, frm, ch):
        via, relay = classify_path(packet, self._low)
        with self.lock:
            if self.point_m is None:
                self._reply("Set titik dulu: pt <meter>  (mis. pt 100)", frm, ch)
                return
            mine = self._point_rows(self.point_m, "manual")
            seq = len(mine) + 1
            row = {"session": self.session, "point_m": self.point_m, "mode": "manual", "seq": seq,
                   "packet_id": packet.get("id", ""), "node": frm, "rx_clock": int(self.clock() * 1000),
                   "rssi": packet.get("rxRssi", ""), "snr": packet.get("rxSnr", ""), "hops": _hops(packet),
                   "rtt_ms": "", "ack": "", "note": text[:24], "via": via, "relay": relay,
                   "rtt_hop1_ms": "", "_target": frm, "_ch": ch}
            self.rows.append(row)
            done = [r for r in mine if r["rtt_ms"] != ""]
            prev = f" rtt{done[-1]['seq']}={_f(done[-1]['rtt_ms'])}ms" if done else ""
            hop = row["hops"] if row["hops"] != "" else "-"
            pong = (f"PONG#{seq} {self.point_m:g}m {seq}/{self.point_n} RSSI{_f(row['rssi'])} "
                    f"SNR{_f(row['snr'], 1)} h{hop} {via.replace(' ', '')} {self._now_str()}{prev}")
            self._save()
        self.log(f"[{self.point_m:g}m #{seq}] {frm} {via} rssi={row['rssi']} snr={row['snr']} h={row['hops']}")
        self._reply_tracked(pong, frm, ch, row)

    # -------- ACK: relay (implisit) vs ujung
    def _handle_ack(self, packet, dec, t_in):
        rid = dec.get("requestId")
        with self.lock:
            item = self.pending.get(rid)
            if not item:
                return
            row, t0, target_num = item
            reason = (dec.get("routing") or {}).get("errorReason", "NONE")
            rtt = round((t_in - t0) / 1e6, 1)
            if reason == "NONE" and packet.get("from") != target_num:
                # ACK implisit: relay meneruskan paket kita. BELUM bukti sampai client -> tetap menunggu.
                if row.get("rtt_hop1_ms", "") == "":
                    row["rtt_hop1_ms"] = rtt
                self._save()
                self.log(f"   paket {rid}: relay {packet.get('from')} meneruskan (hop1 {rtt} ms), tunggu ACK client")
                return
            self.pending.pop(rid, None)
            if reason == "NONE":
                row["rtt_ms"], row["ack"] = rtt, "ACK"
                if row["mode"] == "burst":       # burst: sinyal & jalur = paket ACK dari client
                    row["rssi"], row["snr"] = packet.get("rxRssi", ""), packet.get("rxSnr", "")
                    row["hops"] = _hops(packet)
                    row["via"], row["relay"] = classify_path(packet, self._low)
            else:
                row["ack"] = reason
                if "PKI" in reason or reason in ("NO_CHANNEL", "NO_RESPONSE"):
                    self.log(f"!! DM gagal: {reason}. Kemungkinan public key mismatch -> "
                             f"python tools/node_keys.py pin / forget-peer")
            self._save()
        self.log(f"   ack paket {rid}: {row['ack']} rtt={row['rtt_ms']} ms hop1={row.get('rtt_hop1_ms', '')}")
        if row["ack"] == "ACK" and row["mode"] == "manual" and self.reply == "dm+rangetest":
            txt = (f"R#{row['seq']} {float(row['point_m']):g}m rtt{_f(row['rtt_ms'])}ms "
                   f"rssi{_f(row['rssi'])} snr{_f(row['snr'], 1)}")
            self.send_rangetest(txt, row["_target"], row["_ch"])

    def wait_pending(self, pt, timeout: float | None = None):
        super().wait_pending(pt, timeout)             # sisa = TIMEOUT
        with self.lock:                               # ...kecuali relay sempat meneruskan
            for r in self.rows:
                if r.get("ack") == "TIMEOUT" and r.get("rtt_hop1_ms", "") != "" and _same_point(r["point_m"], pt):
                    r["ack"] = "RELAY_ONLY"
            self._save()

    def _send_summary(self, target, ch, mode="manual"):
        pt = self.point_m
        st = self.summary(pt, mode)
        if st is None:
            self._reply("Belum ada data titik ini.", target, ch)
            return
        n, n_rel = self.via_share(pt, mode)
        line = ps.chat_line(pt, st) + (f" rel{n_rel}/{n}" if n else "")
        self.log(f"== {line}")
        self._reply(line, target, ch)

    # -------- traceroute: SNR tiap hop dua arah
    def traceroute(self, target, ch=0, hop_limit=3, timeout=60.0, chat=True):
        from meshtastic import mesh_pb2, portnums_pb2
        tnum = self._num(target)
        ev, box = threading.Event(), {}

        def on_resp(p):
            box["p"] = p
            ev.set()

        self.log(f"== traceroute ke {target} (hop_limit {hop_limit})")
        try:
            self.iface.sendData(mesh_pb2.RouteDiscovery(), destinationId=target,
                                portNum=portnums_pb2.PortNum.Value("TRACEROUTE_APP"), wantResponse=True,
                                onResponse=on_resp, channelIndex=ch, hopLimit=hop_limit)
        except Exception as e:  # noqa: BLE001
            self.log(f"gagal mengirim traceroute: {e}")
            return None
        if not ev.wait(timeout):
            self.log("   traceroute timeout")
            if chat:
                self._reply("TR timeout", target, ch)
            return None
        dec = box["p"].get("decoded") or {}
        if dec.get("portnum") != "TRACEROUTE_APP":
            reason = (dec.get("routing") or {}).get("errorReason", "?")
            self.log(f"   traceroute gagal: {reason}")
            if chat:
                self._reply(f"TR gagal: {reason}", target, ch)
            return None
        res = parse_traceroute(route_dict(box["p"]), self.my_num, tnum)
        pf = ">".join(self._name(n) for n in res["fwd"])
        pb = ">".join(self._name(n) for n in res["back"])
        pt = f"{self.point_m:g}m " if self.point_m is not None else ""
        line = f"TR {pt}{pf} {fmt_snr(res['snr_fwd'])} | {pb} {fmt_snr(res['snr_back'])}"
        self.log(f"== {line}")
        self._append_trace({"time": datetime.fromtimestamp(self.clock()).strftime("%Y-%m-%d %H:%M:%S"),
                            "point_m": "" if self.point_m is None else self.point_m, "target": target,
                            "path_fwd": pf, "snr_fwd_db": fmt_snr(res["snr_fwd"]), "path_back": pb,
                            "snr_back_db": fmt_snr(res["snr_back"]), "note": ""})
        if chat:
            self._reply(line, target, ch)
        return res

    def _append_trace(self, row: dict) -> None:
        self.trace_csv.parent.mkdir(parents=True, exist_ok=True)
        new = not self.trace_csv.exists()
        with self.trace_csv.open("a", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=TRACE_FIELDS)
            if new:
                w.writeheader()
            w.writerow(row)


# ---------------------------------------------------------------------- CLI
def cmd_nodes(a):
    iface = fp._connect(a.port)
    try:
        reps = parse_repeaters(a.repeater)
        print(f"Node ini (gateway): !{iface.myInfo.my_node_num:08x}\n")
        now, rows = time.time(), []
        for n in iface.nodes.values():
            u, hops, heard = n.get("user", {}), n.get("hopsAway"), n.get("lastHeard") or 0
            if not a.all and ((hops is not None and hops > a.max_hops) or now - heard > a.minutes * 60):
                continue
            rows.append((heard, u.get("id", "?"), u.get("longName", ""), u.get("shortName", ""),
                         n.get("snr", ""), hops, n.get("num")))
        print(f"{'ID':<11}{'nama':<22}{'short':<7}{'SNR':>6}  hops  terakhir didengar")
        for heard, nid, ln, sn, snr, hops, num in sorted(rows, reverse=True):
            ago = f"{int(now - heard)} s lalu" if heard else "-"
            tag = f"  <- repeater {reps[num]}" if num in reps else ""
            print(f"{nid:<11}{ln[:20]:<22}{sn:<7}{_f(snr, 1):>6}  {str(hops) if hops is not None else '-':>4}  {ago}{tag}")
        print("\nNodeDB bisa memuat 80+ node mesh publik: abaikan yang bukan ID tim. Client yang lewat repeater tampil hops=1.")
    finally:
        iface.close()


def cmd_serve(a):
    from pubsub import pub
    iface = fp._connect(a.port)
    t = PingTest3(iface, a.session, repeaters=parse_repeaters(a.repeater), reply=a.reply,
                  default_n=a.n, ack_timeout=a.ack_timeout)
    pub.subscribe(t.on_receive, "meshtastic.receive")
    print(f"Gateway {t.my_id}  sesi '{t.session}'  balasan={a.reply}  repeater={list(t.repeaters.values()) or '-'}")
    print(f"Data: {t.csv}\nDari HP ketik: {HELP3}\nCtrl+C untuk berhenti.")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        t._save()
        iface.close()
        print(f"\nTersimpan. Export: python tools/field_test_3node.py export --session {a.session}")


def cmd_burst(a):
    from pubsub import pub
    iface = fp._connect(a.port)
    t = PingTest3(iface, a.session, repeaters=parse_repeaters(a.repeater), reply="dm", ack_timeout=a.ack_timeout)
    pub.subscribe(t.on_receive, "meshtastic.receive")
    t.point_m = a.point
    try:
        t.burst(a.target, a.count, a.interval, a.channel)
    except KeyboardInterrupt:
        pass
    finally:
        t._save()
        iface.close()


def cmd_trace(a):
    iface = fp._connect(a.port)
    t = PingTest3(iface, a.session, repeaters=parse_repeaters(a.repeater), reply="dm")
    t.point_m = a.point
    try:
        t.traceroute(a.target, a.channel, a.hop_limit, chat=False)
    finally:
        iface.close()


def cmd_export(a):
    fp.cmd_export(argparse.Namespace(session=f"3n_{a.session}"))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p, session=True):
        p.add_argument("--port", required=True)
        if session:
            p.add_argument("--session", required=True, help="mis. direct | relay (file: pingtest_3n_<sesi>.csv)")
        p.add_argument("--repeater", action="append", default=[], metavar="[LABEL=]!ID",
                       help="node repeater, boleh diulang. mis. KT31=!09d3bf28")

    p = sub.add_parser("nodes")
    common(p, session=False)
    p.add_argument("--all", action="store_true")
    p.add_argument("--max-hops", type=int, default=3)
    p.add_argument("--minutes", type=int, default=60)
    p = sub.add_parser("serve")
    common(p)
    p.add_argument("--reply", choices=["dm", "dm+rangetest", "channel"], default="dm")
    p.add_argument("--n", type=int, default=100)
    p.add_argument("--ack-timeout", type=float, default=45.0, help="default 45 s (2 hop lebih lambat dari 30 s)")
    p = sub.add_parser("burst")
    common(p)
    p.add_argument("--target", required=True, help="ID node client, mis. '!09d44508'")
    p.add_argument("--point", type=float, required=True)
    p.add_argument("--count", type=int, default=100)
    p.add_argument("--interval", type=float, default=8.0)
    p.add_argument("--channel", type=int, default=0)
    p.add_argument("--ack-timeout", type=float, default=45.0)
    p = sub.add_parser("trace")
    common(p)
    p.add_argument("--target", required=True)
    p.add_argument("--point", type=float, default=None)
    p.add_argument("--channel", type=int, default=0)
    p.add_argument("--hop-limit", type=int, default=3)
    p = sub.add_parser("export")
    p.add_argument("--session", required=True)
    a = ap.parse_args()
    {"nodes": cmd_nodes, "serve": cmd_serve, "burst": cmd_burst, "trace": cmd_trace, "export": cmd_export}[a.cmd](a)


if __name__ == "__main__":
    main()
