# PRD — Claude Pass → Grup WhatsApp

## Problem Statement

Link Claude guest-pass (`https://claude.ai/referral/<code>`) tersebar di banyak
sumber publik: Reddit, Hacker News, channel Telegram, RSS forum, 4chan. Link
itu sekali pakai dan sering diklaim dalam hitungan detik. Mencarinya manual
buang waktu, dan link yang sudah mati tetap terlihat sama seperti link yang
masih hidup. Anggota grup WhatsApp yang ingin share link tidak punya cara
cepat untuk tahu mana yang masih bisa diklaim.

## Solution

Satu sistem di VPS yang otomatis memindai sumber publik, hanya meneruskan link
yang terverifikasi masih valid ke satu grup WhatsApp, satu pesan per link, lalu
setiap lima menit memeriksa ulang link itu. Kalau link sudah mati, pesan link
tersebut diberi react 🔴 supaya anggota grup langsung lihat mana yang masih
hidup.

## User Stories

1. Sebagai operator, saya ingin sistem memindai sumber publik secara terus
   menerus, supaya saya tidak perlu mencari link secara manual.
2. Sebagai operator, saya ingin setiap link diverifikasi dulu ke API referral,
   supaya grup tidak kebanjiran link mati.
3. Sebagai operator, saya ingin hanya link berstatus `valid` yang dikirim ke
   grup, supaya setiap pesan di grup bisa dipercaya.
4. Sebagai operator, saya ingin satu pesan per link, supaya tiap link bisa
   ditandai sendiri.
5. Sebagai operator, saya ingin pesan link memuat waktu deteksi dalam WIB,
   supaya anggota grup tahu seberapa baru link itu.
6. Sebagai operator, saya ingin pesan link memuat tips klaim singkat, supaya
   anggota grup tidak salah langkah saat mengklaim.
7. Sebagai operator, saya ingin pesan menyebut bahwa link mati akan ditandai 🔴,
   supaya anggota grup tahu arti tanda itu.
8. Sebagai operator, saya ingin link yang sudah pernah dikirim tidak dikirim
   ulang, supaya grup tidak kebanjiran duplikat.
9. Sebagai anggota grup, saya ingin melihat daftar link yang masih valid tanpa
   harus mencoba satu per satu, supaya saya bisa langsung mengklaim yang hidup.
10. Sebagai anggota grup, saya ingin link yang sudah mati diberi tanda 🔴,
    supaya saya tidak membuang waktu mencoba link yang sudah hangus.
11. Sebagai anggota grup, saya ingin tanda 🔴 muncul di pesan link yang
    bersangkutan, supaya jelas link mana yang mati.
12. Sebagai operator, saya ingin pengecekan ulang jalan setiap lima menit per
    link, supaya tanda 🔴 muncul cepat setelah link mati.
13. Sebagai operator, saya ingin jawaban `unverified` (timeout / Cloudflare)
    tidak langsung dianggap mati, supaya link bagus tidak ditandai salah.
14. Sebagai operator, saya ingin pengecekan ulang berhenti setelah sebuah link
    ditandai, supaya tidak ada kerja berulang.
15. Sebagai operator, saya ingin link yang masih hidup berhenti dicek setelah
    tujuh hari, supaya state tidak tumbuh tanpa batas.
16. Sebagai operator, saya ingin pengiriman yang gagal masuk antrean dan
    dicoba lagi dalam 30 menit, supaya link bagus tidak hilang saat WAHA
    sedang bermasalah.
17. Sebagai operator, saya ingin antrean kirim memverifikasi ulang sebelum
    mengirim, supaya link yang mati selama menunggu tidak ikut terkirim.
18. Sebagai operator, saya ingin state tersimpan di disk dan tahan crash,
    supaya restart tidak menyebabkan spam atau kehilangan penanda.
19. Sebagai operator, saya ingin file state yang rusak tidak membuat sistem
    berhenti, supaya loop tetap jalan.
20. Sebagai operator, saya ingin sumber yang punya rate limit (GitHub, Weir,
    Reddit OAuth, SearX) dipanggil tiap lima menit, supaya kuota tidak habis.
21. Sebagai operator, saya ingin satu sumber mati tidak menghentikan sumber
    lain, supaya hasil scan tetap keluar.
22. Sebagai operator, saya ingin bot berjalan di VPS tanpa port terbuka ke
    publik, supaya tidak ada permukaan serangan tambahan.
23. Sebagai operator, saya ingin setup awal cukup dengan scan QR sekali, supaya
    tidak perlu mengurus ulang koneksi WhatsApp tiap hari.
24. Sebagai operator, saya ingin bot memakai nomor kedua, supaya nomor utama
    saya tidak ikut berisiko kalau WhatsApp memblokir akun bot.
25. Sebagai operator, saya ingin log yang jelas saat pengiriman atau react
    gagal, supaya saya bisa diagnosa tanpa membuka banyak file.

## Implementation Decisions

**Modul** (semua di akar repo ini, Python 3.12 stdlib saja):

- **Radar (fork upstream)** — memindai 15 sumber publik, dedupe lewat state
  upstream, verifikasi kode ke endpoint referral, lalu meneruskan yang valid ke
  notifier. Perubahan minimal: satu cabang notifier WhatsApp menggantikan
  Telegram/Discord/GitHub issue.
- **WAHA client (`wa`)** — pembungkus tipis dua endpoint WAHA:
  `send_text(text) -> message_id` dan `add_reaction(message_id, emoji)`. Membaca
  konfigurasi dari environment setiap kali dipanggil, melempar error khusus
  saat WAHA menolak atau tidak bisa dihubungi.
- **Formatter pesan** — fungsi murni yang menghasilkan teks pesan dari kode
  referral dan timestamp, memakai zona Asia/Jakarta.
- **State store** — penyimpanan JSON atomik untuk `sent.json` (kode → message
  id, waktu kirim, waktu cek terakhir, status react, waktu mati) dan
  `pending.json` (antrean kirim). File hilang atau rusak dibaca sebagai kosong.
- **Recheck** — logika murni: diberikan waktu sekarang dan peta state, tentukan
  entri mana yang perlu diverifikasi ulang, lalu mutate state sesuai hasilnya.
  Verifikasi dan react disuntik sebagai fungsi sehingga bisa diuji tanpa
  jaringan.
- **Loop runner** — menjalankan satu tick: kuras antrean pending, jalankan
  radar, jalankan recheck, simpan state. Menyusun daftar sumber yang due
  berdasarkan waktu jalan terakhir per sumber, dan menangkap exception supaya
  loop tidak mati.

**Kontrak antarmuka WAHA** — pengiriman memakai `POST /api/sendText` dengan
`chatId` grup dan `session`; responsnya memberi `id` pesan yang disimpan.
Penandaan memakai `PUT /api/reaction` dengan `messageId`, `reaction`, `session`.

**Aturan state recheck** — entri yang sudah ditandai dilewati; entri lebih tua
dari 7 hari dibuang; entri yang belum lewat 300 detik sejak cek terakhir
dilewati; `valid` dan `unverified` hanya memperbarui waktu cek; `invalid`
memicu react 🔴 lalu menandai selesai; kegagalan react tidak menandai selesai
supaya dicoba lagi.

**Aturan antrean kirim** — entri pending lebih tua dari 30 menit dibuang;
selain itu diverifikasi ulang, dikirim hanya kalau `valid` dan belum ada di
`sent.json`, lalu dipindahkan.

**Keputusan produk** — satu pesan per link; emoji `🔴`; tanpa baris sumber;
template pesan final ada di spesifikasi; pengecekan ulang tidak mengedit pesan
(react saja); interval scan 60 detik; interval cek ulang 300 detik; batas umur
7 hari.

## Testing Decisions

- Test hanya menyentuh perilaku yang terlihat dari luar modul: nilai balik,
  panggilan HTTP yang keluar, isi state di disk, dan panggilan ke fungsi yang
  disuntikkan. Tidak ada test yang memeriksa struktur internal atau helper
  privat.
- Modul yang diuji: WAHA client (shape request, method PUT vs POST, error
  handling), formatter pesan (link + waktu WIB + emoji), state store (round
  trip, file hilang, JSON rusak, penulisan atomik), notifier (dedupe terhadap
  `sent.json`, pencatatan pending saat gagal), recheck (semua aturan state di
  atas), dan loop runner (pengurasan pending, throttle sumber lambat,
  ketahanan terhadap exception).
- Prior art: test offline bergaya `unittest` yang sudah ada di repo upstream
  radar, memalsukan lapisan HTTP dan tidak menyentuh jaringan.

## Out of Scope

- Notifier Telegram, Discord, dan GitHub issue.
- Multi-grup, multi-nomor, dashboard, database.
- Edit pesan untuk mengubah status (hanya react).
- Monetisasi, undangan, atau pengelolaan grup.
- Penghapusan tanda 🔴 ketika link kembali valid.
- Eksekusi dan deploy (dokumen ini tidak menjalankan apa pun).

## Further Notes

- Design: `docs/superpowers/specs/2026-12-24-claude-pass-wa-design.md`
- Plan implementasi: `docs/superpowers/plans/2026-12-24-claude-pass-wa.md`
- Diagram alur: `docs/diagrams/claude-pass-wa-workflow.html`
- WhatsApp Cloud API resmi tidak mendukung pengiriman ke grup, jadi WAHA
  (engine tidak resmi) wajib. Nomor bot adalah nomor kedua karena risiko blokir.
- Repo ini belum punya issue tracker terkonfigurasi; PRD ini disimpan sebagai
  file, bukan issue.
- Pembagian modul di atas adalah titik awal, bukan kontrak mati. Kalau saat
  implementasi ada modul yang perlu dipecah, digabung, atau diubah antarmukanya,
  silakan sesuaikan — yang mengikat hanya alur kerja: scan, kirim hanya yang
  valid, cek ulang lima menit, react merah untuk yang mati.
