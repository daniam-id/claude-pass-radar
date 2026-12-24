# Prompt `/init`

Paste teks di bawah ini ke agen setelah menjalankan `/init` (kalau `/init`
tidak menerima argumen, kirim sebagai pesan biasa).

---

Konteks proyek ini ada di tiga dokumen, baca semuanya dulu sebelum menulis apa pun:

- `docs/prd/claude-pass-wa-prd.md` — tujuan, user story, keputusan implementasi, testing, out of scope
- `docs/superpowers/specs/2026-12-24-claude-pass-wa-design.md` — arsitektur dan detail desain
- `docs/superpowers/plans/2026-12-24-claude-pass-wa.md` — rencana implementasi 8 task
- `docs/diagrams/claude-pass-wa-workflow.html` — diagram alur (buka kalau perlu)

Kode yang sudah ada di repo ini adalah fork upstream `claude-pass-radar`:
`radar.py` (scan + verify + notifier), `sources.py`, `extract.py`, `test_radar.py`.
Semua di akar repo, Python 3.12 stdlib saja.

Tulis file konteks agen (`AGENTS.md` / `CLAUDE.md`) yang membuat agen berikutnya
langsung paham tanpa perlu membaca ulang ketiga dokumen:

1. Tujuan proyek dalam 2-3 baris: radar cari link Claude guest-pass valid dari
   sumber publik, kirim ke grup WhatsApp, cek ulang tiap 5 menit, react 🔴 kalau
   link mati.
2. Alur kerja yang mengikat (yang tidak boleh diubah): hanya status `valid` yang
   dikirim, satu pesan per link, cek ulang 300 detik, batas umur 7 hari,
   antrean pending 30 menit, interval scan 60 detik, sumber lambat 300 detik.
3. Env var wajib: `WAHA_URL`, `WAHA_API_KEY`, `WAHA_SESSION`, `WAHA_GROUP_ID`.
4. Struktur modul yang akan ditambahkan: `wa.py`, `wa_message.py`, `wa_state.py`,
   `wa_notify.py`, `wa_recheck.py`, `run_loop.py`, plus titik sambungnya di
   `radar.py` (blok notifier di `run_scan`).
5. Aturan testing: hanya test perilaku yang terlihat dari luar modul; palsukan
   lapisan HTTP; jangan sentuh jaringan; ikuti gaya `unittest` di `test_radar.py`.
6. Batasan keras: tanpa dependency Python eksternal (stdlib saja), jangan pakai
   notifier Telegram/Discord/GitHub issue, WhatsApp Cloud API resmi tidak bisa
   kirim ke grup jadi wajib lewat WAHA.
7. Perintah yang sering dipakai: `python -m unittest -q`,
   `python radar.py scan --dry-run --only hackernews`.
8. Rujukan: sebut path ketiga dokumen di atas supaya agen bisa buka kalau butuh
   detail. Jangan menyalin isi dokumen utuh ke file konteks.

Pembagian modul di PRD adalah titik awal, bukan kontrak mati — kalau saat
implementasi ada yang perlu disesuaikan, boleh, selama alur kerja di poin 2
tetap jalan. Tulis ini juga di file konteks.

Jangan ubah kode apa pun di langkah ini. Cukup buat file konteksnya.
