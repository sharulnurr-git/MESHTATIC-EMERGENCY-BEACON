"""Statistik + export untuk uji ping Meshtastic (RSSI, SNR, PDR, latensi ms).

Murni Python/pandas, tanpa hardware, supaya bisa di-test. Dipakai oleh
tools/field_test_pinger.py.

Satu baris = satu paket uji. Kolom (ROW_FIELDS):
    session, point_m, mode (manual|burst), seq, packet_id, node, rx_clock,
    rssi, snr, hops, rtt_ms, ack, note

- mode=manual : ping dikirim dari HP via chat; rssi/snr/hops = sinyal ping saat
                diterima gateway (arah buoy -> gateway). rtt_ms = RTT ACK balasan
                (gateway -> buoy -> ACK), diukur dengan SATU jam (laptop).
- mode=burst  : gateway mengirim N probe ke buoy dengan ACK; rtt_ms = RTT tiap probe,
                rssi/snr = sinyal paket ACK yang diterima gateway.
"""
from __future__ import annotations

import csv
import math
from pathlib import Path

import numpy as np
import pandas as pd

ROW_FIELDS = ["session", "point_m", "mode", "seq", "packet_id", "node", "rx_clock",
              "rssi", "snr", "hops", "rtt_ms", "ack", "note"]

# Header mengikuti rangetest.csv bawaan Meshtastic (Android/firmware) supaya bisa
# diimpor ke Google Earth / tool yang sama. Kolom yang tidak kita punya dibiarkan kosong.
RANGETEST_HEADER = ["date", "time", "from", "sender name", "sender lat", "sender long",
                    "rx lat", "rx long", "rx elevation", "rx snr", "distance", "hop limit", "payload"]


def _num(series: pd.Series) -> pd.Series:
    return pd.to_numeric(series, errors="coerce")


def jitter_ms(rtts) -> float:
    """Jitter = rata-rata |selisih RTT berurutan| (ms), gaya RFC 3550 sederhana."""
    a = np.asarray([x for x in rtts if x is not None and not math.isnan(x)], float)
    return float(np.mean(np.abs(np.diff(a)))) if len(a) > 1 else float("nan")


def summarize(df: pd.DataFrame, sent: dict | None = None) -> pd.DataFrame:
    """Ringkasan per (point_m, mode).

    sent: {(point_m, mode): jumlah paket yang DIKIRIM} untuk PDR. Tanpa itu, PDR
    dihitung terhadap jumlah baris (khusus burst: baris = paket yang dikirim).
    PDR manual = paket unik diterima gateway / paket yang dikirim dari HP.
    PDR burst  = probe yang di-ACK / probe yang dikirim (round trip).
    """
    if df.empty:
        return pd.DataFrame()
    df = df.copy()
    for c in ("point_m", "rssi", "snr", "hops", "rtt_ms"):
        df[c] = _num(df[c])
    out = []
    for (pt, mode), g in df.groupby(["point_m", "mode"], sort=True):
        g = g.drop_duplicates(subset=["packet_id"]) if g["packet_id"].notna().any() else g
        key = (float(pt), mode)
        n_sent = (sent or {}).get(key)
        if n_sent is None:
            n_sent = len(g) if mode == "burst" else np.nan
        if mode == "burst":
            n_ok = int(g["rtt_ms"].notna().sum())      # di-ACK = berhasil round trip
        else:
            n_ok = len(g)                              # diterima gateway
        r = g["rtt_ms"].dropna()
        out.append({
            "point_m": pt, "mode": mode, "sent": n_sent, "ok": n_ok,
            "pdr_%": 100.0 * n_ok / n_sent if n_sent and not math.isnan(n_sent) else np.nan,
            "rssi_mean": g.rssi.mean(), "rssi_min": g.rssi.min(), "rssi_max": g.rssi.max(),
            "snr_mean": g.snr.mean(), "snr_min": g.snr.min(), "snr_max": g.snr.max(),
            "snr_std": g.snr.std(ddof=0),
            "rtt_n": len(r), "rtt_min_ms": r.min() if len(r) else np.nan,
            "rtt_mean_ms": r.mean() if len(r) else np.nan,
            "rtt_median_ms": r.median() if len(r) else np.nan,
            "rtt_p95_ms": r.quantile(0.95) if len(r) else np.nan,
            "rtt_max_ms": r.max() if len(r) else np.nan,
            "rtt_std_ms": r.std(ddof=0) if len(r) else np.nan,
            "jitter_ms": jitter_ms(r.tolist()),
        })
    return pd.DataFrame(out)


def chat_line(point_m, stats: dict) -> str:
    """Ringkasan <= ~100 karakter untuk dikirim balik ke chat HP (hemat airtime)."""
    def f(v, nd=0):
        return "-" if v is None or (isinstance(v, float) and math.isnan(v)) else f"{v:.{nd}f}"
    pdr = stats.get("pdr_%")
    return (f"PT{f(point_m)}m {int(stats['ok'])}/{f(stats.get('sent'))} PDR{f(pdr)}% "
            f"RSSI{f(stats['rssi_mean'])}({f(stats['rssi_min'])}) "
            f"SNR{f(stats['snr_mean'], 1)}({f(stats['snr_min'], 1)}) "
            f"RTT{f(stats['rtt_mean_ms'])}ms p95 {f(stats['rtt_p95_ms'])}")


def read_rows(path: Path) -> pd.DataFrame:
    return pd.read_csv(path) if Path(path).exists() else pd.DataFrame(columns=ROW_FIELDS)


def append_row(path: Path, row: dict) -> None:
    """Tulis satu baris langsung ke disk (aman bila laptop mati di tengah uji)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not path.exists()
    with path.open("a", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=ROW_FIELDS, extrasaction="ignore")
        if new:
            w.writeheader()
        w.writerow({k: row.get(k, "") for k in ROW_FIELDS})


def rewrite_rows(path: Path, rows: list[dict]) -> None:
    """Tulis ulang seluruh CSV (dipakai setelah ACK memperbarui baris lama)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=ROW_FIELDS, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in ROW_FIELDS})


def to_rangetest_csv(df: pd.DataFrame, out: Path) -> Path:
    """CSV bergaya rangetest.csv Meshtastic. 'distance' = jarak titik uji (m)."""
    from datetime import datetime
    rows = []
    for _, r in df.iterrows():
        try:
            ts = datetime.fromtimestamp(float(r["rx_clock"]) / 1000.0)
            d, t = ts.strftime("%Y-%m-%d"), ts.strftime("%H:%M:%S.%f")[:-3]
        except (TypeError, ValueError):
            d = t = ""
        payload = (f"seq {r['seq']} pt {r['point_m']}m rssi {r['rssi']} snr {r['snr']} "
                   f"rtt {r['rtt_ms']}ms")
        rows.append([d, t, r["node"], "", "", "", "", "", "", r["snr"], r["point_m"], r["hops"], payload])
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh, quoting=csv.QUOTE_ALL)
        w.writerow(RANGETEST_HEADER)
        w.writerows(rows)
    return out


def export_all(rows_csv: Path, out_dir: Path, sent: dict | None = None) -> dict[str, Path]:
    """Hasilkan: ringkasan CSV, workbook Excel (ringkasan + semua paket), CSV bergaya rangetest."""
    df = read_rows(rows_csv)
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = Path(rows_csv).stem
    summ = summarize(df, sent)
    paths = {}
    paths["summary_csv"] = out_dir / f"{stem}_summary.csv"
    summ.round(2).to_csv(paths["summary_csv"], index=False)
    paths["rangetest_csv"] = to_rangetest_csv(df, out_dir / f"{stem}_rangetest.csv")
    paths["xlsx"] = out_dir / f"{stem}.xlsx"
    with pd.ExcelWriter(paths["xlsx"], engine="openpyxl") as xw:
        summ.round(2).to_excel(xw, sheet_name="Ringkasan per titik", index=False)
        df.to_excel(xw, sheet_name="Semua paket", index=False)
        for ws in xw.book.worksheets:
            ws.freeze_panes = "A2"
            for col in ws.columns:
                width = max(len(str(c.value)) if c.value is not None else 0 for c in col)
                ws.column_dimensions[col[0].column_letter].width = min(max(10, width + 2), 40)
    return paths
