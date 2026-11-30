"""Bandingkan sesi uji 3 node (mis. 'direct' tanpa repeater vs 'relay' dengan repeater).

    python tools/analyze_3node.py data/field/pingtest_3n_direct.csv data/field/pingtest_3n_relay.csv
    python tools/analyze_3node.py data/field/pingtest_3n_*.csv --plot data/field/banding_3node.png

Per (sesi, titik jarak, mode): sent, ok, PDR, RSSI/SNR (hop terakhir di gateway), RTT, dan
'relayed_%' = porsi paket yang sampai lewat repeater (kolom via). Bila file traceroute_<sesi>.csv
ada di folder yang sama, SNR tiap hop dari perintah 'tr' ikut dicetak.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pingstats as ps  # noqa: E402

PREFIX = "pingtest_3n_"


def label_of(path: Path) -> str:
    return path.stem[len(PREFIX):] if path.stem.startswith(PREFIX) else path.stem


def load_sent(path: Path) -> dict:
    p = path.with_name(path.stem + "_sent.json")
    if not p.exists():
        return {}
    return {(float(k.split("|")[0]), k.split("|")[1]): v for k, v in json.loads(p.read_text()).items()}


def relayed_share(df: pd.DataFrame) -> pd.DataFrame:
    """Porsi paket via repeater per (point_m, mode); baris tanpa via (mis. timeout burst) diabaikan."""
    if "via" not in df.columns:
        return pd.DataFrame(columns=["point_m", "mode", "relayed_%"])
    d = df[df["via"].notna() & ~df["via"].isin(["", "?"])].copy()
    d["point_m"] = pd.to_numeric(d["point_m"], errors="coerce")
    d["relayed"] = d["via"] != "direct"
    g = d.groupby(["point_m", "mode"])["relayed"].mean().mul(100).reset_index()
    return g.rename(columns={"relayed": "relayed_%"})


def summarize_file(path: Path) -> pd.DataFrame:
    df = ps.read_rows(path)
    s = ps.summarize(df, load_sent(path))
    if s.empty:
        return s
    s = s.merge(relayed_share(df), on=["point_m", "mode"], how="left")
    s.insert(0, "sesi", label_of(path))
    return s


COLS = ["sesi", "point_m", "mode", "sent", "ok", "pdr_%", "rssi_mean", "snr_mean",
        "rtt_mean_ms", "rtt_p95_ms", "relayed_%"]


def plot(summ: pd.DataFrame, out: Path) -> None:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    d = summ[summ["mode"] == "manual"] if (summ["mode"] == "manual").any() else summ
    fig, ax = plt.subplots(1, 3, figsize=(15, 4.2))
    for sesi, g in d.groupby("sesi"):
        g = g.sort_values("point_m")
        ax[0].plot(g.point_m, g["pdr_%"], "o-", label=sesi)
        ax[1].plot(g.point_m, g.rssi_mean, "o-", label=sesi)
        ax[2].plot(g.point_m, g.rtt_mean_ms, "o-", label=sesi)
    for a, yl in zip(ax, ["PDR (%)", "RSSI rata-rata (dBm)", "RTT rata-rata (ms)"]):
        a.set_xlabel("Jarak client - gateway (m)")
        a.set_ylabel(yl)
        a.grid(alpha=0.3)
        a.legend()
    ax[0].set_ylim(-5, 105)
    fig.tight_layout()
    out.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out, dpi=150)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("csv", nargs="+")
    ap.add_argument("--plot", help="simpan grafik PDR/RSSI/RTT vs jarak ke file PNG ini")
    a = ap.parse_args()
    paths = [Path(p) for p in a.csv]
    summ = pd.concat([summarize_file(p) for p in paths], ignore_index=True)
    if summ.empty:
        sys.exit("tidak ada data")
    print(summ[[c for c in COLS if c in summ.columns]].round(1).to_string(index=False))
    for p in paths:
        tr = p.with_name(f"traceroute_{label_of(p)}.csv")
        if tr.exists():
            print(f"\nSNR per hop (traceroute) sesi {label_of(p)}  [fwd: gateway>...>client, back: client>...>gateway]")
            print(pd.read_csv(tr)[["point_m", "path_fwd", "snr_fwd_db", "path_back", "snr_back_db"]]
                  .to_string(index=False))
    if a.plot:
        plot(summ, Path(a.plot))
        print(f"\ngrafik: {a.plot}")


if __name__ == "__main__":
    main()
