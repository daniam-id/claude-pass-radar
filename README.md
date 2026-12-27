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
   acak (mis. `uuidgen | tr -d '-'`). Semua env var terdokumentasi di
   `.env.example`; `DISABLED_SOURCES` (dipisah koma, mis.
   `reddit_arctic`) melewati sumber tertentu tanpa menghapus kodenya. Sumber
   cepat di-scan tiap `SCAN_INTERVAL_SECONDS` (default 60), sumber lambat tiap
   `SLOW_SOURCE_INTERVAL_SECONDS` (default 300), dan `SOURCE_INTERVAL_SECONDS`
   (mis. `directory=10`) menimpa interval per sumber.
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

## Deploy di atlantic

VPS atlantic memakai QEMU Virtual CPU tanpa x86-64-v2/WASM SIMD, sehingga
image resmi WAHA (sharp 0.35.5) gagal memuat libvips. Port 3000 juga sudah
dipakai aplikasi lain, jadi WAHA di atlantic memakai port 3001.

1. Build image WAHA lokal dengan sharp 0.32.6:

   ```bash
   docker build -f deploy/waha-local.Dockerfile -t waha-local:2026.11.1-sharp032 .
   ```

2. Set di `.env`:

   ```ini
   WAHA_IMAGE=waha-local:2026.11.1-sharp032
   WAHA_HOST_PORT=3001
   WAHA_URL=http://127.0.0.1:3001
   WAHA_DASHBOARD_USERNAME=admin
   WAHA_DASHBOARD_PASSWORD=<password>
   ```

3. Jalankan WAHA (tanpa file override):

   ```bash
   docker compose up -d
   ```

4. Unit systemd di repo sudah memakai `Environment=PYTHONUNBUFFERED=1` dan
   berjalan sebagai `ubuntu`. Kalau sebelumnya service jalan sebagai root,
   pindahkan dulu kepemilikan state sebelum restart:

   ```bash
   sudo chown -R ubuntu:ubuntu state out
   sudo cp deploy/claude-pass-wa.service /etc/systemd/system/
   sudo rm -f /etc/systemd/system/claude-pass-wa.service.d/unbuffered.conf
   sudo systemctl daemon-reload
   sudo systemctl restart claude-pass-wa
   ```

Tanpa `WAHA_IMAGE` dan `WAHA_HOST_PORT`, compose tetap memakai image resmi
`devlikeapro/waha:latest-2026.11.1` di `127.0.0.1:3000` seperti sebelumnya.

## Monitor web

Dashboard read-only untuk memantau service loop, sesi WAHA, link terkirim,
antrean pending, jadwal sumber, dan log terbaru. Hanya stdlib Python.

```bash
python3 monitor.py
```

Default listen di `127.0.0.1:3002` (ubah lewat `MONITOR_PORT`). Endpoint:
`/` (dashboard), `/api/status` (JSON), `/healthz` (`ok`).

Pasang sebagai service:

```bash
sudo cp deploy/claude-pass-monitor.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now claude-pass-monitor
```

Akses dari laptop/HP lewat Tailscale (hanya tailnet, tidak membuka port publik):

```bash
sudo tailscale serve --bg --https=8444 3002
```

Lalu buka `https://atlantic-exit.tail425a62.ts.net:8444`.

Opsional, aktifkan basic auth dengan `MONITOR_USER` dan `MONITOR_PASSWORD` di
`.env`. Jangan pernah mengekspos monitor ke publik tanpa auth: halaman
menampilkan link referral dan log service.

## Verifikasi di IP datacenter (Cloudflare)

`radar.verify_code` mencoba endpoint referral lewat HTTP biasa dulu. Kalau
kena challenge Cloudflare atau error, ia mencoba browser headless:

1. **Obscura** (`OBSCURA_BIN`, lalu `obscura` di `PATH`,
   `~/.local/bin/obscura`, `/opt/obscura/obscura`,
   `~/.capy/work/obscura/obscura`). Dijalankan sebagai
   `obscura fetch <url> --dump original` (timeout 30 detik). Jangan pakai
   `--stealth`: dengan flag itu Obscura macet di halaman "Just a moment...".
2. **Chromium** (`CHROME_BIN`, lalu `chromium`/`google-chrome` di `PATH`,
   atau cache Playwright `~/.cache/ms-playwright/chromium-*/...`). Dijalankan
   dengan `--headless=new --dump-dom`.

Respons JSON `null` (kode tidak ada) dianggap `invalid`. Kalau kedua browser
tidak ada atau gagal, hasilnya `unverified`. Set `VERIFY_BROWSER=0` untuk
mematikan kedua fallback browser.

Di atlantic, pasang binary Obscura v0.2.9
(`obscura-x86_64-linux-stealth.tar.gz`) ke `~/.local/bin/obscura`;
`obscura-worker` tidak diperlukan untuk `fetch`.

## Sumber

Sumber publik yang dipindai: `directory`, `reddit_arctic`, `hackernews`,
`github`, `bluesky`, `mastodon`, `lemmy`, `lobsters`, `fourchan`, `telegram`,
`telegram_embed`, `rss`, `news_rss`, `weir`, `reddit_oauth`, `searx`, `bing`,
`youtube`, `exa`.

- `telegram_embed`: channel Telegram yang preview publiknya ditutup, lewat
  halaman embed per pesan (`t.me/<channel>/<id>?embed=1`). Atur
  `TELEGRAM_EMBED_CHANNELS` dengan format `channel:start_id` (mis.
  `marketinfobansos:190`); kursor disimpan di `state/tg_state.json`.
- `bing`: pencarian web Bing lewat RSS, termasuk filter `site:` untuk
  instagram, x, twitter, threads, tiktok, dan facebook.
- `youtube`: halaman hasil pencarian YouTube (urut tanggal upload). Item tidak
  punya timestamp, jadi hanya ikut kalau `ALLOW_UNDATED=1`.
- `exa`: pencarian Exa API (`POST https://api.exa.ai/search`, query
  `"claude.ai/referral"`, tipe `keyword`, jendela `EXA_WINDOW_MINUTES` default
  180 menit). Atur `EXA_API_KEYS` (dipisah koma) atau `EXA_API_KEY`; key
  dirotasi round-robin dan pindah ke key berikutnya saat kena HTTP 429/402.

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
  `pending.json` (antrean kirim), `loop.json` (jadwal scan sumber),
  `tg_state.json` (kursor `telegram_embed`).
