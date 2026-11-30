"""Uji lapangan RSSI / SNR / PDR / latensi (ms) per titik jarak, dikendalikan dari chat HP.

Jalankan di LAPTOP yang tersambung USB ke node GATEWAY (diam). Buoy + HP bergerak ke tiap titik
(3 m ... 1 km). Semua perintah diketik di chat app Meshtastic HP; balasan (dalam ms) muncul di chat.

    python tools/field_test_pinger.py nodes  --port COM6                  # lihat ID node (target)
    python tools/field_test_pinger.py serve  --port COM6 --session uji1   # mulai layanan ping
    python tools/field_test_pinger.py export --session uji1               # CSV + Excel + rangetest

    serve --reply dm              (default) balasan = DM teks ke pengirim, ada ACK -> RTT ms
    serve --reply dm+rangetest    + paket RANGE_TEST_APP berisi hasil RTT paket itu (dikirim setelah
                                  ACK tiba), supaya ikut masuk app: Debug Panel -> Export rangetest.csv
                                  / Export all packets
    serve --reply channel         balasan broadcast di channel (tanpa ACK -> tidak ada RTT; cadangan
                                  bila DM/PKI bermasalah)

PERINTAH CHAT (kirim dari HP ke node gateway: DM ke gateway ATAU lewat channel, dua-duanya terbaca)
    pt 250        mulai titik 250 m (target 100 ping; ganti: pt 250 50)
    ping | p | teks apa saja   = satu ping manual. Balasan: PONG#12 250m 12/100 RSSI-101 SNR3.5 h0
                                14:03:22.417 rtt11=1843ms   (rtt11 = RTT ACK ping ke-11)
    burst 100 6   gateway mengirim 100 probe ke HP/buoy tiap 6 s (default 5 s), RTT tiap probe
                  dihitung otomatis -> tidak perlu mengetik 100x
    end 100       tutup titik; 100 = jumlah ping yang BENAR-BENAR dikirim (untuk PDR). Balasan = ringkasan
    stat          ringkasan sementara
    help

APA YANG DIUKUR
    RSSI/SNR: sinyal paket yang DITERIMA gateway (arah buoy -> gateway). Arah sebaliknya ada di
              app (rx snr pada export rangetest / all packets milik HP).
    RTT ms:   gateway kirim balasan ke node pengirim dengan want_ack, lalu menghitung waktu sampai
              ACK kembali. Satu jam saja (laptop) -> tidak perlu sinkron jam dengan HP. Termasuk
              kelambatan serial USB (beberapa ms; bukan nol), jadi anggap +-10-20 ms.
    PDR:      manual = ping unik diterima gateway / jumlah yang dikirim (angka dari 'pt' atau 'end');
              burst  = probe yang di-ACK / probe yang dikirim.
    Target:   otomatis = node pengirim pesan (fromId). Untuk burst dari CLI pakai --target '!id'.

UNTESTED di hardware. Logika dites dengan node palsu di tests/test_pinger.py.
Butuh: pip install meshtastic pypubsub pandas openpyxl
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _shared import ROOT  # noqa: E402
import pingstats as ps  # noqa: E402

HELP = "pt <m> [n] | ping | burst <n> [s] | end [sent] | stat"


def _f(v, nd=0, dash="-"):
    try:
        return f"{float(v):.{nd}f}"
    except (TypeError, ValueError):
        return dash


def _hops(pkt):
    hs, hl = pkt.get("hopStart"), pkt.get("hopLimit")
    return hs - hl if isinstance(hs, int) and isinstance(hl, int) else ""


def _channel(pkt):
    ch = pkt.get("channel", 0)
    return ch if isinstance(ch, int) and 0 <= ch < 8 else 0


def parse_command(text: str):
    """-> (cmd, args). cmd in pt|end|stat|burst|help|ping."""
    t = text.strip().lower().lstrip("/#!")
    m = re.fullmatch(r"(?:pt|point|titik)\s+(\d+(?:[.,]\d+)?)(?:\s+(\d+))?", t)
    if m:
        return "pt", [float(m.group(1).replace(",", ".")), int(m.group(2)) if m.group(2) else None]
    m = re.fullmatch(r"end(?:\s+(\d+))?", t)
    if m:
        return "end", [int(m.group(1)) if m.group(1) else None]
    m = re.fullmatch(r"burst\s+(\d+)(?:\s+(\d+(?:[.,]\d+)?))?", t)
    if m:
        return "burst", [int(m.group(1)), float(m.group(2).replace(",", ".")) if m.group(2) else 5.0]
    if t in ("stat", "stats"):
        return "stat", []
    if t in ("help", "?"):
        return "help", []
    return "ping", []


class PingTest:
    def __init__(self, iface, session: str, out_dir: Path | None = None, reply: str = "dm",
                 default_n: int = 100, ack_timeout: float = 30.0,
                 clock=time.time, perf=time.perf_counter_ns, log=print):
        self.iface, self.session, self.reply = iface, session, reply
        self.default_n, self.ack_timeout = default_n, ack_timeout
        self.clock, self.perf, self.log = clock, perf, log
        self.out_dir = Path(out_dir or ROOT / "data" / "field")
        self.csv = self.out_dir / f"pingtest_{session}.csv"
        self.sent_path = self.out_dir / f"pingtest_{session}_sent.json"
        self.rows: list[dict] = []
        if self.csv.exists():
            self.rows = ps.read_rows(self.csv).fillna("").to_dict("records")
        self.sent: dict[str, int] = json.loads(self.sent_path.read_text()) if self.sent_path.exists() else {}
        self.my_num = iface.myInfo.my_node_num
        self.my_id = f"!{self.my_num:08x}"
        self.point_m: float | None = None
        self.point_n = default_n
        self.seen: set = set()
        self.pending: dict[int, tuple] = {}      # packet_id -> (row, t0_ns, target_num)
        self.lock = threading.RLock()

    # ------------------------------------------------------------------ util
    def _save(self) -> None:
        ps.rewrite_rows(self.csv, self.rows)
        self.sent_path.parent.mkdir(parents=True, exist_ok=True)
        self.sent_path.write_text(json.dumps(self.sent, indent=1))

    @staticmethod
    def _key(pt, mode) -> str:
        return f"{float(pt):g}|{mode}"

    def sent_map(self) -> dict:
        return {(float(k.split("|")[0]), k.split("|")[1]): v for k, v in self.sent.items()}

    def _now_str(self) -> str:
        return datetime.fromtimestamp(self.clock()).strftime("%H:%M:%S.%f")[:-3]

    def _point_rows(self, pt, mode):
        return [r for r in self.rows if _same_point(r["point_m"], pt) and r["mode"] == mode]

    def summary(self, pt=None, mode="manual") -> dict | None:
        import pandas as pd
        pt = self.point_m if pt is None else pt
        df = pd.DataFrame(self.rows, columns=ps.ROW_FIELDS)
        df = df[(pd.to_numeric(df["point_m"], errors="coerce") == float(pt)) & (df["mode"] == mode)]
        if df.empty:
            return None
        s = ps.summarize(df, self.sent_map())
        return s.iloc[0].to_dict() if not s.empty else None

    # ------------------------------------------------------------------ kirim
    @staticmethod
    def _num(target) -> int | None:
        if isinstance(target, int):
            return target
        m = re.fullmatch(r"!([0-9a-fA-F]{8})", str(target))
        return int(m.group(1), 16) if m else None

    def send_text(self, text, target, ch=0):
        """DM biasa dengan want_ack (balasan non-pengukuran, mis. 'OK titik', ringkasan)."""
        return self.iface.sendText(text, destinationId=target, wantAck=True, channelIndex=ch)

    def send_rangetest(self, text, target, ch=0):
        from meshtastic import portnums_pb2
        self.iface.sendData(text.encode("utf-8"), destinationId=target,
                            portNum=portnums_pb2.PortNum.Value("RANGE_TEST_APP"),
                            wantAck=False, channelIndex=ch)

    def _reply(self, text, target, ch):
        if self.reply == "channel":
            self.iface.sendText(text, channelIndex=ch)     # broadcast, tanpa ACK -> tanpa RTT
        else:
            self.send_text(text, target, ch)

    # ------------------------------------------------------------------ terima
    def on_receive(self, packet, interface=None):  # noqa: ARG002
        t_in = self.perf()                       # stempel waktu secepat mungkin
        dec = packet.get("decoded") or {}
        port = dec.get("portnum")
        if port == "ROUTING_APP":
            self._handle_ack(packet, dec, t_in)
        elif port == "TEXT_MESSAGE_APP":
            self._handle_text(packet, dec)

    def _handle_ack(self, packet, dec, t_in):
        rid = dec.get("requestId")
        with self.lock:
            item = self.pending.pop(rid, None)
            if not item:
                return
            row, t0, target_num = item
            reason = (dec.get("routing") or {}).get("errorReason", "NONE")
            if reason == "NONE":
                row["rtt_ms"] = round((t_in - t0) / 1e6, 1)
                row["ack"] = "ACK" if packet.get("from") == target_num else "IMPLICIT"
                if row["mode"] == "burst":       # burst: sinyal = paket ACK dari buoy
                    row["rssi"], row["snr"] = packet.get("rxRssi", ""), packet.get("rxSnr", "")
                    row["hops"] = _hops(packet)
            else:
                row["ack"] = reason
                if "PKI" in reason or reason in ("NO_CHANNEL", "NO_RESPONSE"):
                    self.log(f"!! DM gagal: {reason}. Kemungkinan public key mismatch -> "
                             f"python tools/node_keys.py pin / forget-peer")
            self._save()
        self.log(f"   ack paket {rid}: {row['ack']} rtt={row['rtt_ms']} ms")
        if row["ack"] in ("ACK", "IMPLICIT") and row["mode"] == "manual" and self.reply == "dm+rangetest":
            txt = (f"R#{row['seq']} {float(row['point_m']):g}m rtt{_f(row['rtt_ms'])}ms "
                   f"rssi{_f(row['rssi'])} snr{_f(row['snr'], 1)}")
            self.send_rangetest(txt, row["_target"], row["_ch"])

    def _handle_text(self, packet, dec):
        frm = packet.get("fromId")
        if not frm or frm == self.my_id:
            return
        key = (frm, packet.get("id"))
        if key in self.seen:                      # retransmisi / duplikat flooding
            return
        self.seen.add(key)
        text = (dec.get("text") or "").strip()
        ch = _channel(packet)
        cmd, args = parse_command(text)
        if cmd == "pt":
            self.set_point(args[0], args[1])
            self._reply(f"OK titik {args[0]:g}m target {self.point_n} ping. {HELP}", frm, ch)
        elif cmd == "end":
            self.end_point(args[0], reply_to=(frm, ch))
        elif cmd == "stat":
            self._send_summary(frm, ch)
        elif cmd == "help":
            self._reply(HELP, frm, ch)
        elif cmd == "burst":
            if self.point_m is None:
                self._reply("Set titik dulu: pt <meter>", frm, ch)
                return
            threading.Thread(target=self.burst, args=(frm, args[0], args[1], ch), daemon=True).start()
        else:
            self._ping(packet, text, frm, ch)

    # ------------------------------------------------------------------ titik
    def set_point(self, m: float, n: int | None = None):
        with self.lock:
            if self.point_m is not None and self.point_m != m:
                self.log(f"-- titik {self.point_m:g}m ditutup otomatis")
            self.point_m, self.point_n = m, n or self.default_n
            self.sent[self._key(m, "manual")] = self.point_n
            self._save()
        self.log(f"== titik {m:g} m, target {self.point_n} ping")

    def _ping(self, packet, text, frm, ch):
        with self.lock:
            if self.point_m is None:
                self._reply("Set titik dulu: pt <meter>  (mis. pt 100)", frm, ch)
                return
            mine = self._point_rows(self.point_m, "manual")
            seq = len(mine) + 1
            row = {"session": self.session, "point_m": self.point_m, "mode": "manual", "seq": seq,
                   "packet_id": packet.get("id", ""), "node": frm, "rx_clock": int(self.clock() * 1000),
                   "rssi": packet.get("rxRssi", ""), "snr": packet.get("rxSnr", ""), "hops": _hops(packet),
                   "rtt_ms": "", "ack": "", "note": text[:24], "_target": frm, "_ch": ch}
            self.rows.append(row)
            done = [r for r in mine if r["rtt_ms"] != ""]
            prev = f" rtt{done[-1]['seq']}={_f(done[-1]['rtt_ms'])}ms" if done else ""
            hop = row["hops"] if row["hops"] != "" else "-"
            pong = (f"PONG#{seq} {self.point_m:g}m {seq}/{self.point_n} RSSI{_f(row['rssi'])} "
                    f"SNR{_f(row['snr'], 1)} h{hop} {self._now_str()}{prev}")
            self._save()
        self.log(f"[{self.point_m:g}m #{seq}] {frm} rssi={row['rssi']} snr={row['snr']} h={row['hops']}")
        # row['packet_id'] = id ping dari HP (untuk dedup); id balasan hanya dipakai di tabel pending
        self._reply_tracked(pong, frm, ch, row)

    def _reply_tracked(self, text, target, ch, row):
        """Balas ke pengirim dengan ACK; ACK-nya memperbarui rtt_ms pada 'row' ping tersebut."""
        if self.reply == "channel":
            self.iface.sendText(text, channelIndex=ch)     # broadcast, tanpa ACK -> tanpa RTT
            return
        t0 = self.perf()
        pkt = self.iface.sendText(text, destinationId=target, wantAck=True, channelIndex=ch)
        with self.lock:
            self.pending[pkt.id] = (row, t0, self._num(target))

    # ------------------------------------------------------------------ burst
    def burst(self, target, n: int, interval: float = 5.0, ch: int = 0):
        """Gateway mengirim n probe ber-ACK ke target; RTT tiap probe dihitung otomatis."""
        pt = self.point_m
        with self.lock:
            k = self._key(pt, "burst")
            self.sent[k] = self.sent.get(k, 0) + n
            start_seq = len(self._point_rows(pt, "burst"))
        self.log(f"== burst {n} probe @ {pt:g} m ke {target}, interval {interval:g}s")
        try:
            self.iface.sendText(f"BURST {n}x @{pt:g}m int{interval:g}s", destinationId=target,
                                wantAck=False, channelIndex=ch)
        except Exception as e:  # noqa: BLE001
            self.log(f"gagal mengirim: {e}")
            return
        time.sleep(interval)
        for i in range(1, n + 1):
            row = {"session": self.session, "point_m": pt, "mode": "burst", "seq": start_seq + i,
                   "packet_id": "", "node": str(target), "rx_clock": int(self.clock() * 1000),
                   "rssi": "", "snr": "", "hops": "", "rtt_ms": "", "ack": "", "note": "",
                   "_target": target, "_ch": ch}
            with self.lock:
                self.rows.append(row)
            t0 = self.perf()
            pkt = self.iface.sendText(f"PING#{i}/{n} {pt:g}m", destinationId=target, wantAck=True,
                                      channelIndex=ch)
            row["packet_id"] = pkt.id
            with self.lock:
                self.pending[pkt.id] = (row, t0, self._num(target))
            time.sleep(interval)
        self.wait_pending(pt)
        self._send_summary(target, ch, mode="burst")

    # ------------------------------------------------------------------ ringkasan
    def wait_pending(self, pt, timeout: float | None = None):
        deadline = time.monotonic() + (self.ack_timeout if timeout is None else timeout)
        while time.monotonic() < deadline:        # timeout pakai jam nyata; self.perf hanya untuk RTT
            with self.lock:
                left = [i for i, (r, *_x) in self.pending.items() if _same_point(r["point_m"], pt)]
            if not left:
                return
            time.sleep(0.05)
        with self.lock:                          # sisa = TIMEOUT
            for i, (r, *_x) in list(self.pending.items()):
                if _same_point(r["point_m"], pt):
                    r["ack"] = "TIMEOUT"
                    del self.pending[i]
            self._save()

    def _send_summary(self, target, ch, mode="manual"):
        pt = self.point_m
        st = self.summary(pt, mode)
        if st is None:
            self._reply("Belum ada data titik ini.", target, ch)
            return
        line = ps.chat_line(pt, st)
        self.log(f"== {line}")
        self._reply(line, target, ch)

    def end_point(self, sent: int | None = None, reply_to=None, wait: bool = True):
        if self.point_m is None:
            return
        with self.lock:
            if sent:
                self.sent[self._key(self.point_m, "manual")] = sent
            self._save()

        def finish():
            self.wait_pending(self.point_m)
            if reply_to:
                self._send_summary(reply_to[0], reply_to[1])
            else:
                st = self.summary(self.point_m)
                self.log(f"== {ps.chat_line(self.point_m, st)}" if st else "== (kosong)")

        if wait:
            threading.Thread(target=finish, daemon=True).start()
        else:
            finish()


def _same_point(a, b) -> bool:
    try:
        return float(a) == float(b)
    except (TypeError, ValueError):
        return False


# ---------------------------------------------------------------------- CLI
def _connect(port):
    import meshtastic.serial_interface
    return meshtastic.serial_interface.SerialInterface(port)


def cmd_nodes(a):
    iface = _connect(a.port)
    try:
        print(f"Node ini (gateway): !{iface.myInfo.my_node_num:08x}\n")
        now = time.time()
        rows = []
        for n in iface.nodes.values():
            u, hops, heard = n.get("user", {}), n.get("hopsAway"), n.get("lastHeard") or 0
            if not a.all and (hops not in (0, None) or now - heard > 3600):
                continue
            rows.append((heard, u.get("id", "?"), u.get("longName", ""), u.get("shortName", ""),
                         n.get("snr", ""), hops))
        print(f"{'ID':<11}{'nama':<22}{'short':<7}{'SNR':>6}  hops  terakhir didengar")
        for heard, nid, ln, sn, snr, hops in sorted(rows, reverse=True):
            ago = f"{int(now - heard)} s lalu" if heard else "-"
            print(f"{nid:<11}{ln[:20]:<22}{sn:<7}{_f(snr, 1):>6}  {str(hops) if hops is not None else '-':>4}  {ago}")
        print("\nTarget = node buoy yang HP-nya mengirim ping. Pada 'serve' target otomatis = pengirim pesan.")
    finally:
        iface.close()


def cmd_serve(a):
    from pubsub import pub
    iface = _connect(a.port)
    t = PingTest(iface, a.session, reply=a.reply, default_n=a.n, ack_timeout=a.ack_timeout)
    pub.subscribe(t.on_receive, "meshtastic.receive")
    print(f"Gateway {t.my_id}  sesi '{a.session}'  balasan={a.reply}\nData: {t.csv}")
    print(f"Dari HP ketik: {HELP}\nCtrl+C untuk berhenti.")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        t._save()
        iface.close()
        print(f"\nTersimpan. Export: python tools/field_test_pinger.py export --session {a.session}")


def cmd_burst(a):
    from pubsub import pub
    iface = _connect(a.port)
    t = PingTest(iface, a.session, reply="dm", ack_timeout=a.ack_timeout)
    pub.subscribe(t.on_receive, "meshtastic.receive")
    t.point_m = a.point
    try:
        t.burst(a.target, a.count, a.interval, a.channel)
    except KeyboardInterrupt:
        pass
    finally:
        t._save()
        iface.close()


def cmd_export(a):
    d = ROOT / "data" / "field"
    rows = d / f"pingtest_{a.session}.csv"
    sent_p = d / f"pingtest_{a.session}_sent.json"
    sent = {}
    if sent_p.exists():
        sent = {(float(k.split('|')[0]), k.split('|')[1]): v for k, v in json.loads(sent_p.read_text()).items()}
    paths = ps.export_all(rows, d, sent)
    for k, v in paths.items():
        print(f"{k:14} {v}")
    print(ps.summarize(ps.read_rows(rows), sent).round(2).to_string(index=False))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("nodes")
    p.add_argument("--port", required=True)
    p.add_argument("--all", action="store_true", help="termasuk node jauh/lama (NodeDB bisa 80+ node dari mesh publik)")
    p = sub.add_parser("serve")
    p.add_argument("--port", required=True)
    p.add_argument("--session", required=True)
    p.add_argument("--reply", choices=["dm", "dm+rangetest", "channel"], default="dm")
    p.add_argument("--n", type=int, default=100, help="target ping per titik (default 100)")
    p.add_argument("--ack-timeout", type=float, default=30.0)
    p = sub.add_parser("burst")
    p.add_argument("--port", required=True)
    p.add_argument("--session", required=True)
    p.add_argument("--target", required=True, help="node ID buoy, mis. '!09d44508'")
    p.add_argument("--point", type=float, required=True, help="jarak titik (m)")
    p.add_argument("--count", type=int, default=100)
    p.add_argument("--interval", type=float, default=5.0)
    p.add_argument("--channel", type=int, default=0)
    p.add_argument("--ack-timeout", type=float, default=30.0)
    p = sub.add_parser("export")
    p.add_argument("--session", required=True)
    a = ap.parse_args()
    {"nodes": cmd_nodes, "serve": cmd_serve, "burst": cmd_burst, "export": cmd_export}[a.cmd](a)


if __name__ == "__main__":
    main()
