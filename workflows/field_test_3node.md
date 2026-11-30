# Workflow: field_test_3node

## Objective
Mengukur PDR, RSSI/SNR, RTT, jalur (direct / via repeater) dan SNR tiap hop pada skenario 3 node (Client KT29 → Repeater KT31 → Base KT30), lalu membandingkannya dengan baseline tanpa repeater pada titik jarak yang sama.

## Inputs
- Node: **KT30** `!09d3ef1c` (Client Base, USB ke laptop) · **KT29** `!09d44508` (Client, bersama HP) · **KT31** `!09d3bf28` (Repeater, role ROUTER)
- Port serial KT30 (contoh di bawah: `COM10`; cek lewat `meshtastic --info --port COMx`, Owner harus UNIBA TE)
- Daftar titik jarak (mis. 250, 500, 750, 1000 m). Titik terjauh sengaja **di luar jangkauan maksimal hasil uji 2 node**.
- Nama sesi baru untuk tiap pengujian (`direct`, `relay`, ...). Nama yang sama = data lama ditambah.

## Tools
- `tools/field_test_3node.py` — `nodes | serve | burst | trace | export` (mewarisi `field_test_pinger.py`)
- `tools/analyze_3node.py` — tabel + grafik perbandingan antar sesi
- `tools/field_test_pinger.py` — uji 2 node lama (tidak diubah)

## Steps

### 0. Persiapan (sekali)
```powershell
cd C:\esp32beacon\emergency-positioning-beacon-meshtatic
.venv\Scripts\activate                      # bila memakai venv
pip install -r requirements.txt
python -m pytest tests
```
Cek di app: region MY_919, preset LONG_FAST, slot 16, PSK channel sama di ketiga node; KT31 role ROUTER; beacon KT29 tegak (atau mode senyap: tahan tombol ≥ 10 s) agar pesan otomatis SOS/PERINGATAN tidak terhitung sebagai ping.

### 1. Baseline tanpa repeater — sesi `direct` (KT31 **OFF**)
```powershell
python tools/field_test_3node.py nodes --port COM10 --repeater KT31=!09d3bf28
python tools/field_test_3node.py serve --port COM10 --session direct --repeater KT31=!09d3bf28
```
`nodes`: KT29 harus muncul dengan hops 0. Lalu biarkan `serve` jalan. Di setiap titik, ketik dari HP KT29 (chat ke KT30):
```
pt 250
burst 100 8
```
Ulangi `pt <m>` + `burst 100 8` untuk titik berikutnya. Ringkasan tiap burst dibalas otomatis ke chat HP. Selesai semua titik: `Ctrl+C` di terminal, lalu:
```powershell
python tools/field_test_3node.py export --session direct
```

### 2. Dengan repeater — sesi `relay` (KT31 **ON**, diam di tengah rute)
Titik jarak dan interval burst **sama persis** dengan sesi `direct`.
```powershell
python tools/field_test_3node.py serve --port COM10 --session relay --repeater KT31=!09d3bf28
```
Di setiap titik, dari HP:
```
pt 250
tr
burst 100 8
```
`tr` (traceroute) dijalankan **sebelum** burst agar tidak mengganggu pengukuran; hasilnya SNR tiap hop dua arah, termasuk link client→repeater. Selesai: `Ctrl+C`, lalu:
```powershell
python tools/field_test_3node.py export --session relay
```

### 2b. Alternatif tanpa HP (dari laptop, `serve` HARUS dihentikan dulu)
```powershell
python tools/field_test_3node.py burst --port COM10 --session relay --repeater KT31=!09d3bf28 --target '!09d44508' --point 500 --count 100 --interval 8
python tools/field_test_3node.py trace --port COM10 --session relay --repeater KT31=!09d3bf28 --target '!09d44508' --point 500
```

### 3. Analisis
```powershell
python tools/analyze_3node.py data/field/pingtest_3n_direct.csv data/field/pingtest_3n_relay.csv --plot data/field/banding.png
```
Baca: kolom `pdr_%` (direct vs relay per jarak), `relayed_%` (porsi paket yang lewat repeater), `rssi_mean`/`snr_mean` (hop terakhir ke base), `rtt_mean_ms`/`rtt_p95_ms`. Pada jarak di luar jangkauan langsung, PDR `relay` seharusnya naik dan `relayed_%` mendekati 100.

## Outputs
Semua di `data/field/` (gitignored):
- `pingtest_3n_<sesi>.csv` (data mentah per paket, kolom `via`, `relay`, `rtt_hop1_ms`), `_summary.csv`, `.xlsx`, `_rangetest.csv`
- `traceroute_<sesi>.csv` (SNR per hop dari perintah `tr`/`trace`)
- `banding.png` (PDR, RSSI, RTT vs jarak)

## Edge Cases & Learnings
- **Satu program per port.** `nodes`, `serve`, `burst`, `trace` tidak bisa jalan bersamaan di COM yang sama. Tutup juga app lain (Meshtastic CLI, serial monitor, web flasher).
- **Wildcard `*` tidak diperluas PowerShell** untuk program Python: tulis path file satu per satu.
- `analyze_field_test.py` hanya untuk CSV dari `meshtastic_logger.py` (punya kolom `scenario`), **bukan** untuk `pingtest_*.csv`.
- RSSI/SNR di CSV = hop terakhir yang diterima base. Bila `via` = repeater, itu link repeater→base, bukan client→repeater (lihat `tr`).
- Status ack: `ACK` = konfirmasi dari client; `RELAY_ONLY` = repeater meneruskan tapi ACK client tidak datang; `TIMEOUT` = tidak ada konfirmasi sama sekali; `PKI_*` = masalah public key → `python tools/node_keys.py pin` atau `serve --reply channel` (tanpa RTT).
- Kolom `via` kosong/`N hop`: field `relayNode` tidak tersedia di paket (cek versi firmware dan library `meshtastic`).
- Jarak pada `pt <m>` hanya label ketikan: ukur jarak sebenarnya (GPS/Google Earth) dan catat terpisah.
- Menjalankan ulang pengujian: pakai nama sesi baru (`relay2`), jangan memakai ulang nama lama.
- **UNTESTED di hardware** (logika dites dengan node palsu di `tests/test_pinger_3node.py`). Catat temuan di sini setelah uji pertama.
