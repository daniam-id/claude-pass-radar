# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Tujuan

Radar mencari link Claude guest-pass (`https://claude.ai/referral/<code>`) yang masih valid dari sumber publik dan mengirimnya ke satu grup WhatsApp lewat WAHA. Tiap link dicek ulang setiap 5 menit; kalau sudah mati, pesannya diberi react 🔴. Semuanya jalan di satu VPS, tanpa port terbuka ke publik.

Repo ini fork dari `claude-pass-radar`. `README.md` masih menjelaskan perilaku upstream (GitHub Actions + Discord/Telegram/issue), bukan target proyek ini.

## Perintah

```bash
python -m unittest -q                                   # semua test, offline
python -m unittest -q test_radar.AggregateTests         # satu kelas
python -m unittest -q test_radar.TelegramTests.test_parse   # satu test
python radar.py scan --dry-run --only hackernews        # scan nyata, tanpa notifikasi dan tanpa tulis state
python radar.py sources                                 # daftar nama sumber
```

`--dry-run` tetap mengakses jaringan dan menulis `out/findings.json`. Tidak ada build step atau linter.

## Alur kerja yang mengikat

Jangan diubah tanpa persetujuan pengguna:

- Hanya status `valid` yang dikirim. `invalid` dan `unverified` tidak dikirim.
- Satu pesan per link, tidak pernah dikirim dobel. Cek `sent.json` sebelum kirim.
- Scan tiap 60 detik. Sumber lambat (`github`, `weir`, `reddit_oauth`, `searx`) tiap 300 detik.
- Cek ulang tiap link per 300 detik. `invalid`: react 🔴 sekali, lalu berhenti dicek. `valid` dan `unverified`: hanya perbarui waktu cek.
- React yang gagal tidak menandai link selesai; coba lagi nanti.
- Entri `sent.json` berumur lebih dari 7 hari dibuang.
- Kiriman yang gagal masuk antrean pending, diverifikasi ulang sebelum dikirim, dan dibuang setelah 30 menit.

Pembagian modul di bawah adalah titik awal, bukan kontrak mati. Modul boleh dipecah, digabung, atau diubah antarmukanya selama alur di atas tetap jalan.

## Batasan keras

- Python 3.12, stdlib saja. Tanpa dependency eksternal, termasuk pytest.
- Jangan pakai notifier Telegram, Discord, atau GitHub issue. Set `ISSUE_FALLBACK=0` (default di kode: aktif).
- WhatsApp Cloud API resmi tidak bisa mengirim ke grup, jadi wajib lewat WAHA (`POST /api/sendText`, `PUT /api/reaction`).

## Env var wajib

| Variabel | Isi |
|---|---|
| `WAHA_URL` | `http://127.0.0.1:3000` |
| `WAHA_API_KEY` | dari setup WAHA, dikirim di header `X-Api-Key` |
| `WAHA_SESSION` | `default` |
| `WAHA_GROUP_ID` | `<id>@g.us` |

## Arsitektur yang sudah ada

`sources.py` mengambil `Item` mentah, `extract.py` mengekstrak dan menyaring kode, `radar.py` mengatur sisanya. Urutan di `radar.run_scan`:

1. Semua fetcher di registry `sources.SOURCES` jalan paralel. Satu sumber gagal tidak menghentikan yang lain; `SkipSource` berarti sumber opsional belum dikonfigurasi.
2. `aggregate_items` membuang item basi dan menggabungkan kandidat per kode.
3. Kode yang sudah ada di `state/seen.json` dibuang, sisanya dicek `verify_code` (`valid` / `invalid` / `unverified`; semua exception menjadi `unverified`).
4. Hasil ditulis ke `out/findings.json`, lalu masuk blok notifier.
5. `seen.json` hanya disimpan kalau `delivered` bernilai `True`.

Semua HTTP lewat `sources.http_get`. Itu juga titik untuk memalsukan jaringan di test.

## Modul yang akan ditambahkan

Semua di akar repo. Cek dulu mana yang sudah ada.

| Modul | Tugas |
|---|---|
| `wa.py` | Client WAHA: `send_text`, `add_reaction`, `WahaError`. Env dibaca tiap panggilan. |
| `wa_message.py` | `format_pass(code, sent_at)`: teks pesan, waktu WIB. Template persis ada di spec. |
| `wa_state.py` | Baca/tulis JSON atomik untuk `state/sent.json` dan `state/pending.json`. File hilang atau rusak dibaca sebagai kosong. |
| `wa_notify.py` | `send_fresh`: kirim link baru, catat ke `sent.json` atau `pending.json`. |
| `wa_recheck.py` | Cek ulang dan react 🔴. Fungsi verify dan react disuntik. |
| `run_loop.py` | Satu tick: kuras pending, scan sumber yang due, recheck, simpan state. |

Titik sambung: blok notifier di `radar.run_scan`, mulai dari `delivered = True` (nomor baris di rencana sudah meleset). Blok itu menerima `fresh` dengan semua status, jadi saring `status == "valid"` di sini.

## Jebakan

- `http_get` default `retries=1` dan mengulang juga saat timeout. Untuk `sendText` pakai `retries=0`, kalau tidak pesan bisa terkirim dobel.
- `delivered = False` membuat seluruh batch muncul lagi di scan berikutnya. Kode yang sudah ada di `pending.json` harus mempertahankan `found_at`, supaya batas 30 menit tetap berlaku.
- `wa_notify`/`wa_recheck` butuh `radar.verify_code`, sedangkan `radar` memanggil `wa_notify`. Hindari import melingkar.
- Rencana melewati entri `reacted` sebelum mengecek umur, jadi entri itu tidak pernah terhapus. Spec meminta batas 7 hari untuk semua entri: cek umur lebih dulu.
- `weir` punya throttle sendiri, `WEIR_MIN_INTERVAL_SECONDS`, default 1800 detik.
- `.github/workflows/monitor.yml` masih menjalankan radar upstream tiap 5 menit. Tanpa notifier lain, workflow itu membuat GitHub issue.

## Testing

- Uji hanya perilaku yang terlihat dari luar modul: nilai balik, request HTTP yang keluar, isi state di disk, panggilan ke fungsi yang disuntik. Jangan uji helper privat.
- Palsukan lapisan HTTP. Test tidak boleh menyentuh jaringan.
- Ikuti gaya `unittest` di `test_radar.py`. Contoh di rencana memakai `monkeypatch` dan pytest; terjemahkan ke `unittest.mock.patch`.
- Test di folder `tests/` butuh `tests/__init__.py`. Tanpa itu `python -m unittest -q` melewatinya tanpa error.
- Timestamp contoh di Task 3 rencana salah. 2026-12-24 15:22 WIB = `1798100520`.

## Rujukan

Buka hanya kalau butuh detail:

- `docs/prd/claude-pass-wa-prd.md`: user story, keputusan, out of scope
- `docs/superpowers/specs/2026-12-24-claude-pass-wa-design.md`: desain, template pesan, error handling
- `docs/superpowers/plans/2026-12-24-claude-pass-wa.md`: rencana 8 task, antarmuka tiap modul
- `docs/diagrams/claude-pass-wa-workflow.html`: diagram alur (file besar, buka di browser)
