import csv
import sys
import threading
import types
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import field_test_pinger as fp  # noqa: E402
import pingstats as ps  # noqa: E402

GW = 0x09D3EF1C
BUOY = 0x09D44508
BUOY_ID = f"!{BUOY:08x}"


class FakeIface:
    def __init__(self, auto_ack=None):
        self.myInfo = types.SimpleNamespace(my_node_num=GW)
        self.sent, self.data, self._id = [], [], 1000
        self.auto_ack = auto_ack            # fungsi(packet_id) dipanggil ~10 ms setelah kirim (meniru airtime)

    def sendText(self, text, destinationId="^all", wantAck=False, channelIndex=0):
        self._id += 1
        self.sent.append({"text": text, "dest": destinationId, "ack": wantAck, "ch": channelIndex, "id": self._id})
        if wantAck and self.auto_ack:
            threading.Timer(0.01, self.auto_ack, args=(self._id,)).start()
        return types.SimpleNamespace(id=self._id)

    def sendData(self, data, destinationId="^all", portNum=0, wantAck=False, channelIndex=0):
        self.data.append({"data": data, "dest": destinationId, "port": portNum, "ack": wantAck})


class Clock:
    t = 0

    def __call__(self):
        return self.t


def text_pkt(num, pid, text, rssi=-100, snr=4.0, hs=3, hl=3):
    return {"from": num, "fromId": f"!{num:08x}", "id": pid, "rxRssi": rssi, "rxSnr": snr, "hopStart": hs,
            "hopLimit": hl, "channel": 0, "decoded": {"portnum": "TEXT_MESSAGE_APP", "text": text}}


def ack_pkt(num, req, reason="NONE", rssi=-95, snr=6.0):
    return {"from": num, "rxRssi": rssi, "rxSnr": snr, "hopStart": 3, "hopLimit": 3,
            "decoded": {"portnum": "ROUTING_APP", "requestId": req, "routing": {"errorReason": reason}}}


def make(tmp_path, reply="dm", iface=None, clock=None, log=None):
    clock = clock or Clock()
    t = fp.PingTest(iface or FakeIface(), "s", out_dir=tmp_path, reply=reply, ack_timeout=0.05,
                    perf=clock, clock=lambda: 1_700_000_000.123, log=log or (lambda *_: None))
    return t, clock


# ---------------------------------------------------------------- parser
def test_parse_command():
    assert fp.parse_command("pt 250") == ("pt", [250.0, None])
    assert fp.parse_command("/PT 0,5 50") == ("pt", [0.5, 50])
    assert fp.parse_command("end") == ("end", [None])
    assert fp.parse_command("end 87") == ("end", [87])
    assert fp.parse_command("burst 100 6") == ("burst", [100, 6.0])
    assert fp.parse_command("burst 50") == ("burst", [50, 5.0])
    assert fp.parse_command("stat")[0] == "stat" and fp.parse_command("help")[0] == "help"
    assert fp.parse_command("ping")[0] == "ping" and fp.parse_command("halo")[0] == "ping"


# ---------------------------------------------------------------- manual ping
def test_manual_flow_rtt_pdr_and_chat(tmp_path):
    t, clock = make(tmp_path)
    iface = t.iface
    t.on_receive(text_pkt(BUOY, 1, "pt 250 4"))
    assert iface.sent[-1]["text"].startswith("OK titik 250m") and t.sent["250|manual"] == 4

    t.on_receive(text_pkt(BUOY, 2, "p", rssi=-97, snr=5.5))
    pong1 = iface.sent[-1]
    assert pong1["dest"] == BUOY_ID and pong1["ack"] is True          # target otomatis = pengirim
    assert pong1["text"].startswith("PONG#1 250m 1/4 RSSI-97 SNR5.5 h0 ") and len(pong1["text"]) < 90
    clock.t = 1_843_200_000                                            # ACK tiba 1843.2 ms kemudian
    t.on_receive(ack_pkt(BUOY, pong1["id"]))
    assert t.rows[0]["rtt_ms"] == 1843.2 and t.rows[0]["ack"] == "ACK"

    clock.t = 2_000_000_000
    t.on_receive(text_pkt(BUOY, 3, "p", rssi=-105, snr=1.5))
    pong2 = iface.sent[-1]
    assert "rtt1=1843ms" in pong2["text"]                              # RTT ping sebelumnya di chat
    clock.t = 2_900_000_000
    t.on_receive(ack_pkt(BUOY, pong2["id"]))
    assert t.rows[1]["rtt_ms"] == 900.0

    t.on_receive(text_pkt(BUOY, 4, "p", rssi=-101, snr=3.0))           # ACK tidak pernah datang
    t.on_receive(text_pkt(BUOY, 4, "p", rssi=-101, snr=3.0))           # duplikat/retransmisi diabaikan
    assert len(t.rows) == 3

    t.end_point(4, reply_to=(BUOY_ID, 0), wait=False)                  # 4 dikirim, 3 diterima
    assert t.rows[2]["ack"] == "TIMEOUT"
    line = iface.sent[-1]["text"]
    assert "PT250m 3/4 PDR75%" in line and "RTT1372ms" in line and len(line) < 110

    saved = list(csv.DictReader((tmp_path / "pingtest_s.csv").open(encoding="utf-8")))
    assert [r["rtt_ms"] for r in saved] == ["1843.2", "900.0", ""] and saved[2]["ack"] == "TIMEOUT"


def test_ping_before_point_is_rejected(tmp_path):
    t, _ = make(tmp_path)
    t.on_receive(text_pkt(BUOY, 1, "ping"))
    assert t.iface.sent[-1]["text"].startswith("Set titik dulu") and t.rows == []


def test_own_messages_and_other_ports_ignored(tmp_path):
    t, _ = make(tmp_path)
    t.on_receive(text_pkt(GW, 1, "pt 10"))
    t.on_receive({"from": BUOY, "fromId": BUOY_ID, "id": 9, "decoded": {"portnum": "POSITION_APP"}})
    assert t.iface.sent == [] and t.point_m is None


def test_pki_failure_is_reported_with_hint(tmp_path):
    logs = []
    t, _ = make(tmp_path, log=logs.append)
    t.on_receive(text_pkt(BUOY, 1, "pt 10 5"))
    t.on_receive(text_pkt(BUOY, 2, "p"))
    t.on_receive(ack_pkt(GW, t.iface.sent[-1]["id"], reason="PKI_UNKNOWN_PUBKEY"))
    assert t.rows[0]["ack"] == "PKI_UNKNOWN_PUBKEY" and t.rows[0]["rtt_ms"] == ""
    assert any("node_keys.py" in str(m) for m in logs)


def test_channel_reply_mode_is_broadcast_without_rtt(tmp_path):
    t, _ = make(tmp_path, reply="channel")
    t.on_receive(text_pkt(BUOY, 1, "pt 10 5"))
    t.on_receive(text_pkt(BUOY, 2, "p"))
    assert t.iface.sent[-1]["dest"] == "^all" and t.iface.sent[-1]["ack"] is False
    assert t.pending == {} and t.rows[0]["rtt_ms"] == ""


def test_rangetest_copy_carries_measured_rtt(tmp_path):
    mod = types.ModuleType("meshtastic")
    pb = types.ModuleType("meshtastic.portnums_pb2")
    pb.PortNum = types.SimpleNamespace(Value=lambda name: {"RANGE_TEST_APP": 66}[name])
    mod.portnums_pb2 = pb
    sys.modules["meshtastic"], sys.modules["meshtastic.portnums_pb2"] = mod, pb
    try:
        t, clock = make(tmp_path, reply="dm+rangetest")
        t.on_receive(text_pkt(BUOY, 1, "pt 100 5"))
        t.on_receive(text_pkt(BUOY, 2, "p", rssi=-90, snr=7.0))
        assert t.iface.data == []                                      # belum: tunggu ACK dulu (hindari tabrakan TX)
        clock.t = 1_843_000_000
        t.on_receive(ack_pkt(BUOY, t.iface.sent[-1]["id"]))
        d = t.iface.data[-1]
        assert d["port"] == 66 and d["ack"] is False
        assert d["data"].decode() == "R#1 100m rtt1843ms rssi-90 snr7.0"
    finally:
        sys.modules.pop("meshtastic", None)
        sys.modules.pop("meshtastic.portnums_pb2", None)


# ---------------------------------------------------------------- burst
def test_burst_measures_every_probe_and_summarises(tmp_path):
    holder = {}
    iface = FakeIface(auto_ack=lambda pid: holder["t"].on_receive(ack_pkt(BUOY, pid, rssi=-92, snr=5.0)))
    t = fp.PingTest(iface, "b", out_dir=tmp_path, ack_timeout=2.0, log=lambda *_: None)
    holder["t"] = t
    t.point_m = 100.0
    t.burst(BUOY_ID, 5, 0.03, 0)
    burst_rows = [r for r in t.rows if r["mode"] == "burst"]
    assert len(burst_rows) == 5 and all(r["ack"] == "ACK" for r in burst_rows)
    assert all(5 < r["rtt_ms"] < 1000 for r in burst_rows)             # ~10 ms timer + overhead
    assert all(r["rssi"] == -92 and r["snr"] == 5.0 for r in burst_rows)
    assert "PT100m 5/5 PDR100%" in iface.sent[-1]["text"]


# ---------------------------------------------------------------- pingstats
def _df():
    rows = []
    for i, (rssi, snr, rtt) in enumerate([(-100, 4.0, 1000.0), (-102, 3.0, 1200.0), (-104, 2.0, 1100.0)], 1):
        rows.append({"session": "s", "point_m": 500, "mode": "manual", "seq": i, "packet_id": i, "node": BUOY_ID,
                     "rx_clock": 1_700_000_000_000 + i * 1000, "rssi": rssi, "snr": snr, "hops": 0,
                     "rtt_ms": rtt, "ack": "ACK", "note": "p"})
    return pd.DataFrame(rows, columns=ps.ROW_FIELDS)


def test_summarize_values():
    s = ps.summarize(_df(), {(500.0, "manual"): 4}).iloc[0]
    assert s["ok"] == 3 and s["sent"] == 4 and s["pdr_%"] == 75.0
    assert s["rssi_mean"] == -102 and s["rssi_min"] == -104 and s["snr_min"] == 2.0
    assert s["rtt_mean_ms"] == 1100 and s["rtt_median_ms"] == 1100 and s["rtt_min_ms"] == 1000
    assert abs(s["jitter_ms"] - 150.0) < 1e-9                          # (|1200-1000| + |1100-1200|) / 2


def test_export_all_creates_csv_xlsx_and_rangetest(tmp_path):
    src = tmp_path / "pingtest_x.csv"
    ps.rewrite_rows(src, _df().to_dict("records"))
    paths = ps.export_all(src, tmp_path, {(500.0, "manual"): 4})
    assert all(p.exists() for p in paths.values())
    header = next(csv.reader(paths["rangetest_csv"].open(encoding="utf-8")))
    assert header == ps.RANGETEST_HEADER
    xl = pd.ExcelFile(paths["xlsx"])
    assert xl.sheet_names == ["Ringkasan per titik", "Semua paket"]
    assert len(xl.parse("Semua paket")) == 3 and xl.parse("Ringkasan per titik").iloc[0]["pdr_%"] == 75.0
