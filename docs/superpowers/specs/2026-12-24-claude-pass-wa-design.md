# Claude Pass → WhatsApp Group — Design

## Intent

Otomatis scrape link referral Claude guest-pass yang valid dari sumber publik,
kirim ke satu grup WhatsApp, lalu tandai link yang sudah mati dengan react 🔴
supaya anggota grup tahu mana yang masih bisa diklaim.

## Goals

- Radar jalan terus di VPS, scan sumber publik tiap ~1 menit.
- Hanya link `valid` (hasil cek `claude.ai/api/referral/code/<code>`) yang dikirim ke grup.
- Tiap link punya pesan sendiri di grup, jadi react menempel ke link yang tepat.
- Tiap 5 menit sejak dikirim, link dicek ulang. Kalau tidak lagi `valid`, pesannya dikasih react 🔴, sekali saja.
- State (link mana yang sudah dikirim, message id-nya, sudah di-react atau belum) selamat walau service restart.

## Non-goals

- Telegram / Discord / GitHub issue — dimatikan.
- Multi-grup, multi-nomor, dashboard, database.
- Monetisasi atau sistem undangan.
- Verifikasi ulang link yang sudah di-react.

## Constraints & facts

- `claude-pass-radar` cuma punya notifier Discord, Telegram, dan GitHub issue.
  Tidak ada WhatsApp. Perlu fork + satu notifier baru.
- WhatsApp Cloud API resmi tidak bisa kirim ke grup. Wajib unofficial (WAHA,
  engine Baileys/NOWEB). Nomor bot kena risiko ban → pakai nomor kedua.
- WAHA endpoint yang dipakai: `POST /api/sendText` (balik `id` pesan) dan
  `PUT /api/reaction` (butuh `messageId`, `reaction`, `session`).
- `verify_code()` balik tiga nilai: `valid`, `invalid`, `unverified`. Timeout /
  Cloudflare / 404 → `unverified`, bukan `invalid`.
- Guest pass sekali pakai dan sering diklaim dalam hitungan detik, jadi latensi
  scan penting. Cron 5 menit terlalu lambat; loop internal 60 detik lebih baik.

## Approaches

Yang dipertimbangkan:

1. **Semua di VPS** — WAHA (docker, localhost) + fork radar jalan lokal dengan
   systemd, state di file lokal. Terpilih.
2. **Radar di GitHub Actions, WAHA di VPS** — butuh endpoint WAHA kebuka ke
   publik atau tunnel (Cloudflare/ngrok), plus API key di secrets. Menambah
   satu permukaan jaringan tanpa benefit.
3. **Baileys/whatsapp-web.js langsung di dalam proses** — harus nangani QR,
   reconnect, update protokol sendiri. WAHA sudah mengerjakan itu.

Pilihan: **1**. Satu mesin, nggak ada port kebuka ke luar, tidak butuh GitHub
Actions sama sekali.

## Design

### Komponen

- **WAHA** — docker compose, listen `127.0.0.1:3000`, session `default`,
  satu kali scan QR pakai nomor kedua. Bot harus sudah jadi anggota grup.
  API key lokal disimpan di env.
- **Fork radar** — salinan `claude-pass-radar` di repo ini (folder
  ``), ditambah modul notifier WhatsApp.
- **`wa_checker.py`** (baru) — pengecek ulang link yang sudah dikirim,
  jalan sebagai bagian loop radar.
- **State** — `state/sent.json`: map `code → {message_id, chat_id, sent_at,
  last_checked_at, reacted}`. Terpisah dari `state/seen.json` milik radar.
- **Antrean kirim** — `state/pending.json`: map `code → {url, sources,
  found_at}` untuk link valid yang belum berhasil dikirim ke WAHA. Dihapus begitu
  `sendText` sukses dan entri pindah ke `sent.json`.

### Alur

1. Radar scan semua sumber seperti biasa, dedupe lewat `seen.json`.
2. Kandidat yang lolos filter → `verify_code()`.
3. Hanya status `valid` yang dikirim. `invalid` dan `unverified` tidak dikirim,
   tetap tercatat di `seen.json` supaya tidak diulang.
4. Untuk tiap link valid: `POST /api/sendText` ke `WAHA_GROUP_ID`, satu pesan
   per link. Template (tanpa baris sumber):

   ```
   🎁 *CLAUDE PASS — 7 HARI GRATIS*

   🔗 https://claude.ai/referral/<code>

   🕐 Masuk 15:22 WIB

   _Cara klaim:_
   • Buka di browser incognito atau akun yang belum pernah Pro
   • Verifikasi kartu $0, batalkan sebelum hari ke-8

   ⚡ Sekali pakai. Kalau link sudah mati nanti ada tanda 🔴.
   ```

   Waktu diambil dari `sent_at` di zona `Asia/Jakarta`. WhatsApp tidak punya
   blok kutipan lewat `sendText`, jadi tips ditulis sebagai baris bullet biasa.
   Response `id` disimpan ke `sent.json` bersama `sent_at`.
5. Setiap putaran loop (tiap 60 detik), untuk tiap entri `sent.json`:
   kalau `now - last_checked_at >= 300` detik → `verify_code()` lagi.
   - `valid` → update `last_checked_at`, lanjut.
   - `invalid` → `PUT /api/reaction` dengan `reaction: "🔴"` pada `message_id`,
     set `reacted: true`.
   - `unverified` → update `last_checked_at`, tidak react; dicoba lagi 5 menit
     kemudian.
6. Entri dengan `reacted: true` tidak dicek lagi. Entri yang masih `valid`
   setelah 7 hari dihentikan pengecekannya (guest pass berlaku 7 hari).

### Error handling

- WAHA mati / `sendText` gagal → log. Link masuk `pending.json` dan tidak ditulis
  ke `seen.json` penanda `sent`. Putaran berikutnya `verify_code()` dijalankan
  ulang sebelum kirim. Entri `pending.json` yang umurnya > 30 menit dibuang,
  karena umur sumber upstream (30 menit–24 jam) sudah lewat.
- Kirim ulang setelah timeout → bisa dobel pesan. Dicegah dengan cek code sudah
  ada di `sent.json` sebelum kirim; kalau sudah, `pending.json` dibersihkan.
- `reaction` gagal → log, `reacted` tetap `false`, dicoba lagi putaran berikut.
- `verify_code()` exception → dianggap `unverified`, jangan react.
- Batas umur 7 hari berlaku untuk semua entri `sent.json` (termasuk yang masih
  `unverified`), supaya file tidak tumbuh tanpa batas.

### Konfigurasi (env)

| Variable | Nilai |
|---|---|
| `WAHA_URL` | `http://127.0.0.1:3000` |
| `WAHA_API_KEY` | dari setup WAHA |
| `WAHA_SESSION` | `default` |
| `WAHA_GROUP_ID` | dari `/api/{session}/groups`, format `<id>@g.us` |
| `SCAN_INTERVAL_SECONDS` | `60` |
| `SLOW_SOURCE_INTERVAL_SECONDS` | `300` (github, weir, reddit_oauth, searx) |
| `RECHECK_INTERVAL_SECONDS` | `300` |
| `ISSUE_FALLBACK` | `0` |

### Yang diputuskan di sini (bukan oleh user)

- Satu pesan per link, bukan batch — react nggak bisa nempel ke satu baris di
  dalam pesan gabungan.
- Emoji react `🔴`.
- Interval scan 60 detik, interval cek ulang 300 detik. Sumber yang punya rate
  limit (github, weir, reddit_oauth, searx) dijalankan tiap 5 menit, bukan 60
  detik — 60 request/jam persis di batas GitHub.
- Batas pengecekan 7 hari per link.
- State `sent.json` terpisah dari `seen.json`.

### Yang masih terbuka

- Apakah bot perlu juga kirim pesan pengantar saat start / reconnect.
