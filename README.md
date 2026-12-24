# Claude Pass Radar → WhatsApp

Radar memindai sumber publik untuk link Claude guest-pass
(`https://claude.ai/referral/<code>`), memverifikasi ke API referral, lalu
mengirim link yang `valid` ke satu grup WhatsApp lewat WAHA — satu pesan per
link. Tiap link dicek ulang setiap 5 menit; kalau sudah mati, pesannya diberi
react 🔴.

Semua jalan di satu VPS. WAHA listen di `127.0.0.1:3000`, tidak ada port yang
terbuka ke publik.

## Prasyarat

- Python 3.12 (stdlib saja, tanpa dependency eksternal)
- Docker + Docker Compose
- Nomor WhatsApp kedua yang sudah jadi anggota grup tujuan

## Setup

1. Salin `.env.example` menjadi `.env`, lalu isi `WAHA_API_KEY` dengan secret
   acak (mis. `uuidgen | tr -d '-'`).
2. Nyalakan WAHA:

   ```bash
   docker compose up -d
   ```

3. Buka dashboard WAHA di `http://127.0.0.1:3000`, login dengan API key, buat
   atau start session `default`, lalu scan QR dengan nomor bot.
4. Cari ID grup tujuan lewat API:

   ```bash
   curl -H "X-Api-Key: $WAHA_API_KEY" http://127.0.0.1:3000/api/default/groups
   ```

   Salin `id` grup (format `<id>@g.us`) ke `WAHA_GROUP_ID` di `.env`.
5. Pasang unit systemd lalu jalankan:

   ```bash
   sudo cp deploy/claude-pass-wa.service /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now claude-pass-wa
   ```

6. Cek log:

   ```bash
   journalctl -u claude-pass-wa -f
   ```

## Verifikasi manual

Kirim satu pesan uji ke grup:

```bash
curl -X POST "$WAHA_URL/api/sendText" \
  -H "X-Api-Key: $WAHA_API_KEY" \
  -H "Content-Type: application/json" \
  -d "{\"chatId\": \"$WAHA_GROUP_ID\", \"text\": \"tes\", \"session\": \"$WAHA_SESSION\"}"
```

Jalankan satu tick loop:

```bash
python3 -c "import run_loop, time; run_loop.tick(time.time())"
```

## Test

```bash
python3 -m unittest -q
```

## Catatan

- `.github/workflows/monitor.yml` masih menjalankan radar upstream; jangan
  dipakai untuk deployment ini.
- State ada di `state/`: `seen.json` (radar), `sent.json` (link terkirim),
  `pending.json` (antrean kirim), `loop.json` (jadwal sumber lambat).
