import csv
import sys
import threading
import time
import types
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "tests"))

import analyze_3node as an  # noqa: E402
import field_test_3node as f3  # noqa: E402
import pingstats as ps  # noqa: E402
from test_pinger import BUOY, BUOY_ID, GW, Clock, FakeIface, text_pkt  # noqa: E402

REP = 0x09D3BF28                      # byte relay = 0x28
REPS = {REP: "KT31"}


class Fake3(FakeIface):
    """FakeIface + sendData bergaya traceroute (wantResponse/onResponse/hopLimit)."""

    def __init__(self, auto_ack=None, tr_response=None):
        super().__init__(auto_ack)
        self.tr_response = tr_response

    def sendData(self, data, destinationId="^all", portNum=0, wantAck=False, wantResponse=False,
                 onResponse=None, channelIndex=0, hopLimit=None):
        self.data.append({"dest": destinationId, "port": portNum, "resp": wantResponse, "hop": hopLimit})
        if onResponse and self.tr_response is not None:
            threading.Timer(0.01, onResponse, args=(self.tr_response,)).start()


def pkt_relayed(num, pid, text, rssi=-100, snr=4.0, relay=REP & 0xFF, hs=3, hl=2):
    p = text_pkt(num, pid, text, rssi=rssi, snr=snr, hs=hs, hl=hl)
    p["relayNode"] = relay
    return p


def ack(num, req, reason="NONE", rssi=-95, snr=6.0, hs=3, hl=3, relay=None):
    p = {"from": num, "rxRssi": rssi, "rxSnr": snr, "hopStart": hs, "hopLimit": hl,
         "decoded": {"portnum": "ROUTING_APP", "requestId": req, "routing": {"errorReason": reason}}}
    if relay is not None:
        p["relayNode"] = relay
    return p


def make(tmp_path, iface=None, clock=None, log=None, reply="dm"):
    clock = clock or Clock()
    t = f3.PingTest3(iface or Fake3(), "s", repeaters=REPS, out_dir=tmp_path, reply=reply, ack_timeout=0.05,
                     perf=clock, clock=lambda: 1_700_000_000.123, log=log or (lambda *_: None))
    return t, clock


# ---------------------------------------------------------------- fungsi murni
def test_parse_repeaters():
    assert f3.parse_repeaters(["KT31=!09d3bf28", "!09d44508"]) == {REP: "KT31", BUOY: "REP"}
    assert f3.parse_repeaters(None) == {}
    try:
        f3.parse_repeaters(["KT31=bukan-id"])
        raise AssertionError("harus gagal")
    except ValueError as e:
        assert "KT31" in str(e)


def test_classify_path():
    low = {0x28: "KT31"}
    assert f3.classify_path({"from": BUOY, "hopStart": 3, "hopLimit": 3, "relayNode": BUOY & 0xFF}, low)[0] == "direct"
    assert f3.classify_path({"from": BUOY, "hopStart": 3, "hopLimit": 2, "relayNode": 0x28}, low) == ("via KT31", "0x28")
    assert f3.classify_path({"from": BUOY, "hopStart": 3, "hopLimit": 2, "relayNode": 0x77}, low)[0] == "via 77"
    assert f3.classify_path({"from": BUOY, "hopStart": 3, "hopLimit": 1}, low)[0] == "2 hop"      # tanpa relayNode
    assert f3.classify_path({"from": BUOY, "relayNode": BUOY & 0xFF}, low)[0] == "direct"        # tanpa hopStart
    assert f3.classify_path({"from": BUOY}, low)[0] == "?"


def test_parse_traceroute_snr_scaling():
    r = f3.parse_traceroute({"route": [REP], "snrTowards": [27, 22], "routeBack": [REP],
                             "snrBack": [24, -128]}, GW, BUOY)
    assert r["fwd"] == [GW, REP, BUOY] and r["back"] == [BUOY, REP, GW]
    assert r["snr_fwd"] == [6.75, 5.5] and r["snr_back"] == [6.0, None]
    assert f3.fmt_snr(r["snr_back"]) == "6.0/-" and f3.fmt_snr([]) == "-"
    d = f3.parse_traceroute({"snrTowards": [20], "snrBack": [16]}, GW, BUOY)                       # langsung
    assert d["fwd"] == [GW, BUOY] and d["snr_fwd"] == [5.0]


# ---------------------------------------------------------------- alur ping lewat repeater
def test_relayed_ping_waits_for_end_ack_and_reports_path(tmp_path):
    t, clock = make(tmp_path)
    t.on_receive(text_pkt(BUOY, 1, "pt 800 3"))
    assert "tr" in t.iface.sent[-1]["text"]                                   # bantuan memuat perintah baru

    t.on_receive(pkt_relayed(BUOY, 2, "p", rssi=-108, snr=-2.5))
    pong = t.iface.sent[-1]
    assert "h1 viaKT31" in pong["text"] and pong["dest"] == f"!{BUOY:08x}" and len(pong["text"]) < 100
    row = t.rows[0]
    assert row["via"] == "via KT31" and row["relay"] == "0x28" and row["hops"] == 1

    clock.t = 1_200_000_000                                                   # ACK implisit dari REPEATER
    t.on_receive(ack(REP, pong["id"], relay=REP & 0xFF))
    assert row["rtt_hop1_ms"] == 1200.0 and row["rtt_ms"] == "" and row["ack"] == ""
    assert pong["id"] in t.pending                                            # belum selesai

    clock.t = 3_400_000_000                                                   # ACK UJUNG dari client
    t.on_receive(ack(BUOY, pong["id"], hs=3, hl=2, relay=REP & 0xFF))
    assert row["rtt_ms"] == 3400.0 and row["ack"] == "ACK" and row["rtt_hop1_ms"] == 1200.0
    assert pong["id"] not in t.pending


def test_relay_only_when_end_ack_never_arrives(tmp_path):
    t, clock = make(tmp_path)
    t.on_receive(text_pkt(BUOY, 1, "pt 800 3"))
    t.on_receive(pkt_relayed(BUOY, 2, "p"))
    t.on_receive(pkt_relayed(BUOY, 3, "p"))
    clock.t = 900_000_000
    t.on_receive(ack(REP, t.iface.sent[-2]["id"]))                            # paket 1: hanya relay
    clock.t = 1_500_000_000
    t.on_receive(ack(BUOY, t.iface.sent[-1]["id"], hs=3, hl=2, relay=0x28))   # paket 2: ujung OK
    t.end_point(3, reply_to=(f"!{BUOY:08x}", 0), wait=False)
    assert [r["ack"] for r in t.rows] == ["RELAY_ONLY", "ACK"]
    line = t.iface.sent[-1]["text"]
    assert "rel2/2" in line and len(line) < 130
    saved = list(csv.DictReader((tmp_path / "pingtest_3n_s.csv").open(encoding="utf-8")))
    assert list(saved[0].keys()) == f3.ROW_FIELDS_3N
    assert saved[0]["ack"] == "RELAY_ONLY" and saved[0]["via"] == "via KT31" and saved[0]["rtt_hop1_ms"] == "900.0"


def test_direct_packets_counted_separately(tmp_path):
    t, _ = make(tmp_path)
    t.on_receive(text_pkt(BUOY, 1, "pt 300 2"))
    p = text_pkt(BUOY, 2, "p", hs=3, hl=3)
    p["relayNode"] = BUOY & 0xFF
    t.on_receive(p)
    t.on_receive(pkt_relayed(BUOY, 3, "p"))
    assert [r["via"] for r in t.rows] == ["direct", "via KT31"]
    assert t.via_share(300.0) == (2, 1)


def test_burst_records_path_from_end_ack_and_ignores_relay_ack(tmp_path):
    holder = {}

    def auto(pid):
        t = holder["t"]
        t.on_receive(ack(REP, pid))                                           # relay dulu (implisit)
        t.on_receive(ack(BUOY, pid, rssi=-101, snr=-1.0, hs=3, hl=2, relay=0x28))

    iface = Fake3(auto_ack=auto)
    t = f3.PingTest3(iface, "b", repeaters=REPS, out_dir=tmp_path, ack_timeout=2.0, log=lambda *_: None)
    holder["t"] = t
    t.point_m = 800.0
    t.burst(f"!{BUOY:08x}", 3, 0.03, 0)
    rows = [r for r in t.rows if r["mode"] == "burst"]
    assert len(rows) == 3 and all(r["ack"] == "ACK" for r in rows)
    assert all(r["via"] == "via KT31" and r["hops"] == 1 and r["rssi"] == -101 for r in rows)
    assert all(r["rtt_hop1_ms"] != "" and r["rtt_hop1_ms"] <= r["rtt_ms"] for r in rows)
    assert "PDR100%" in iface.sent[-1]["text"] and "rel3/3" in iface.sent[-1]["text"]


def test_session_reloads_existing_rows_with_extra_columns(tmp_path):
    t, _ = make(tmp_path)
    t.on_receive(text_pkt(BUOY, 1, "pt 500 2"))
    t.on_receive(pkt_relayed(BUOY, 2, "p"))
    t2, _ = make(tmp_path)
    assert len(t2.rows) == 1 and t2.rows[0]["via"] == "via KT31" and t2.sent["500|manual"] == 2


# ---------------------------------------------------------------- traceroute
def _install_fake_meshtastic():
    mod = types.ModuleType("meshtastic")
    mesh, port = types.ModuleType("meshtastic.mesh_pb2"), types.ModuleType("meshtastic.portnums_pb2")
    mesh.RouteDiscovery = lambda: object()
    port.PortNum = types.SimpleNamespace(Value=lambda n: {"TRACEROUTE_APP": 70}[n])
    mod.mesh_pb2, mod.portnums_pb2 = mesh, port
    sys.modules.update({"meshtastic": mod, "meshtastic.mesh_pb2": mesh, "meshtastic.portnums_pb2": port})


def _remove_fake_meshtastic():
    for k in ("meshtastic", "meshtastic.mesh_pb2", "meshtastic.portnums_pb2"):
        sys.modules.pop(k, None)


def test_traceroute_via_chat_command_logs_csv_and_replies(tmp_path):
    resp = {"decoded": {"portnum": "TRACEROUTE_APP",
                        "traceroute": {"route": [REP], "snrTowards": [27, 22], "routeBack": [REP], "snrBack": [24, 28]}}}
    _install_fake_meshtastic()
    try:
        t, _ = make(tmp_path, iface=Fake3(tr_response=resp))
        t.point_m = 800.0
        t.on_receive(text_pkt(BUOY, 1, "tr"))
        for _ in range(100):                                                   # thread daemon
            if t.iface.sent:
                break
            time.sleep(0.02)
    finally:
        _remove_fake_meshtastic()
    assert t.iface.data[0]["resp"] is True and t.iface.data[0]["port"] == 70 and t.iface.data[0]["hop"] == 3
    reply = t.iface.sent[-1]["text"]
    assert reply == "TR 800m ef1c>KT31>4508 6.8/5.5 | 4508>KT31>ef1c 6.0/7.0"
    rows = list(csv.DictReader((tmp_path / "traceroute_s.csv").open(encoding="utf-8")))
    assert rows[0]["snr_back_db"] == "6.0/7.0" and rows[0]["point_m"] == "800.0"


def test_traceroute_error_and_timeout_are_reported(tmp_path):
    _install_fake_meshtastic()
    try:
        bad = {"decoded": {"portnum": "ROUTING_APP", "routing": {"errorReason": "NO_RESPONSE"}}}
        t, _ = make(tmp_path, iface=Fake3(tr_response=bad))
        assert t.traceroute(f"!{BUOY:08x}", timeout=2) is None
        assert t.iface.sent[-1]["text"] == "TR gagal: NO_RESPONSE"
        t2, _ = make(tmp_path, iface=Fake3(tr_response=None))
        assert t2.traceroute(f"!{BUOY:08x}", timeout=0.05, chat=False) is None and t2.iface.sent == []
    finally:
        _remove_fake_meshtastic()


# ---------------------------------------------------------------- analisis
def _write_session(tmp_path, label, via_list, rtt):
    t = f3.PingTest3(Fake3(), label, repeaters=REPS, out_dir=tmp_path, log=lambda *_: None)
    for i, via in enumerate(via_list, 1):
        t.rows.append({"session": t.session, "point_m": 800, "mode": "manual", "seq": i, "packet_id": i, "node": BUOY_ID,
                       "rx_clock": 1_700_000_000_000 + i, "rssi": -108, "snr": -2.0, "hops": 0 if via == "direct" else 1,
                       "rtt_ms": rtt, "ack": "ACK", "note": "p", "via": via, "relay": "", "rtt_hop1_ms": ""})
    t.sent["800|manual"] = 4
    t._save()
    return t.csv


def test_analyze_compares_sessions(tmp_path):
    a = _write_session(tmp_path, "direct", ["direct"], 1000.0)
    b = _write_session(tmp_path, "relay", ["via KT31", "via KT31", "direct"], 2500.0)
    s = pd.concat([an.summarize_file(a), an.summarize_file(b)], ignore_index=True)
    assert list(s["sesi"]) == ["direct", "relay"] and list(s["pdr_%"]) == [25.0, 75.0]
    assert list(s["relayed_%"].round(1)) == [0.0, 66.7]
    out = tmp_path / "banding.png"
    an.plot(s, out)
    assert out.exists() and out.stat().st_size > 1000
    assert an.label_of(b) == "relay"


def test_old_two_node_csv_still_summarizes(tmp_path):
    src = tmp_path / "pingtest_lama.csv"
    ps.rewrite_rows(src, [{"session": "lama", "point_m": 100, "mode": "manual", "seq": 1, "packet_id": 1,
                           "node": BUOY_ID, "rx_clock": 1, "rssi": -90, "snr": 5.0, "hops": 0, "rtt_ms": 900.0,
                           "ack": "ACK", "note": "p"}])
    s = an.summarize_file(src)
    assert s.iloc[0]["ok"] == 1 and pd.isna(s.iloc[0]["relayed_%"])
