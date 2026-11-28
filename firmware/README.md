# Firmware notes (Beacon node)

Meshtastic stock firmware covers LoRa mesh, GPS position broadcast and routing. Beacon-specific behaviour is NOT stock and lives in `MPU6050Sensor.h/.cpp` (class dipanggil oleh `AccelerometerThread` bawaan Meshtastic, jadi tidak ada pembaca MPU6050 kedua).

| Feature | Approach |
|---|---|
| Satu sumber sudut | Semua keputusan memakai **satu** sudut: tilt total antara vektor gravitasi saat ini dan vektor gravitasi saat kalibrasi. Roll (X) dan Pitch (Y) hanya untuk informasi. |
| Multifunction Button (GPIO5) | Aksi ditentukan saat tombol **dilepas**: **< 4 s** = SOS manual; **4 s sampai < 10 s** = kalibrasi; **>= 10 s** = toggle **mode senyap**. Cooldown 2 s antar aksi. |
| Kalibrasi | Rata-rata 100 sampel vektor gravitasi disimpan ke NVS. Setelah selesai semua sudut = 0 dan dikirim notifikasi `KALIBRASI SELESAI: semua sudut sudah 0 derajat X=0.0 Y=0.0 Z=0.0`. |
| Mode senyap | Menahan semua notifikasi otomatis (PERINGATAN, KAPAL AMAN, SOS CAPSIZE/CLEARED, KALIBRASI SELESAI). **SOS manual tetap aktif.** Hanya di RAM: reboot = aktif lagi. |
| Peringatan miring (> 45°) | Masuk MIRING bila tilt > 45°, kembali AMAN bila tilt < 40° (hysteresis). Log serial tiap 2 s selama miring, ulang pesan mesh tiap 30 s. |
| Auto-trigger capsize (> 70°) | Tilt > 70° selama 5 s → `SOS CAPSIZE`, diulang tiap 60 s. Batal bila tilt < 60° selama 5 s → `SOS CLEARED`. |
| Posisi | Bila belum ada posisi, pesan memakai teks `NOFIX` sebagai pengganti `0.0000000,0.0000000`. |

## State machine kemiringan (satu-satunya)

```
AMAN --(tilt > 45°)--> MIRING --(tilt > 70° selama 5 s)--> CAPSIZE
 ^                       |                                    |
 +---(tilt < 40°)--------+                                    |
 +----------(tilt < 60° selama 5 s, kirim SOS CLEARED)--------+
```

| Transisi | Pesan mesh |
|---|---|
| AMAN → MIRING | `PERINGATAN KAPAL MIRING >45deg <pos> X=.. Y=.. Z=..` |
| MIRING → AMAN | `KAPAL AMAN: Kemiringan normal <pos> X=.. Y=.. Z=..` |
| MIRING → CAPSIZE | `SOS CAPSIZE <pos> tilt=N X=.. Y=.. Z=..` |
| CAPSIZE → MIRING/AMAN | `SOS CLEARED <pos> tilt=N X=.. Y=.. Z=..` |

Catatan: `tilt=N` selalu sama dengan Z. X = roll, Y = pitch, Z = tilt total, semuanya relatif terhadap pose kalibrasi.

## Penggunaan Tombol GPIO5

1. **SOS manual:** tekan dan lepas < 4 detik → `!!! EMERGENCY !!! MANUAL SOS <pos> X=.. Y=.. Z=..` (prioritas ALERT). Selalu terkirim, termasuk saat mode senyap.
2. **Kalibrasi:** posisikan beacon pada posisi tegak/acuan, tahan tombol ≥ 4 detik lalu **lepas sebelum 10 detik**. Log serial memberi petunjuk saat 4 s dan 10 s terlewati.
3. **Mode senyap:** tahan ≥ 10 detik lalu lepas → toggle. Saat diaktifkan/dinonaktifkan dikirim satu pesan status (`NOTIF DIMATIKAN ...` / `NOTIF DIAKTIFKAN ...`); matikan lewat `MUTE_ANNOUNCE_TO_MESH 0`.

## Wiring

| Component | GPIO | Notes |
|---|---|---|
| MPU6050 SDA | GPIO41 | Wire1 (I2C bus 2) |
| MPU6050 SCL | GPIO42 | Wire1 (I2C bus 2) |
| Multifunction Button | **GPIO5** | Active LOW, internal pull-up. Hubungkan tombol antara GPIO5 dan GND (tanpa resistor eksternal). |
| NEO-7M GPS RX | GPIO48 | (via `position.rx_gpio`) |
| NEO-7M GPS TX | GPIO47 | (via `position.tx_gpio`) |

## Konfigurasi (macro di MPU6050Sensor.h)

`TILT_THRESHOLD_DEG 45`, `TILT_CLEAR_DEG 40`, `TILT_FILTER_ALPHA 0.1`, `CAPSIZE_TILT_TRIGGER_DEG 70`, `CAPSIZE_TILT_CLEAR_DEG 60`, `CAPSIZE_HOLD_MS 5000`, `CAPSIZE_REPEAT_MS 60000`, `CALIBRATION_HOLD_MS 4000`, `MUTE_HOLD_MS 10000`, `MUTE_ANNOUNCE_TO_MESH 1`, `MUTE_BLOCKS_CAPSIZE_SOS 1`.

## Migrasi

Format kalibrasi di NVS berubah (vektor gravitasi, bukan offset sudut). Offset lama diabaikan, jadi **kalibrasi ulang sekali** setelah flash.

## Build & flash

```powershell
$env:PIP_USER = "0"
python tools/firmware_flash.py --port COM10
```
