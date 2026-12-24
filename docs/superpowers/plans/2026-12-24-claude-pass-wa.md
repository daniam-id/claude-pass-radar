# Claude Pass → WhatsApp Group Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Fork `claude-pass-radar` so valid Claude guest-pass links are posted to a
WhatsApp group through WAHA and get a 🔴 react when they die.

**Architecture:** Semua di satu VPS. WAHA (docker, `127.0.0.1:3000`) pegang sesi
WhatsApp. Fork radar jalan sebagai service systemd dengan loop 60 detik: scan →
kirim yang valid → baca ulang state → cek ulang link tiap 5 menit → react 🔴
kalau mati. State di file JSON lokal.

**Tech Stack:** Python 3.12 stdlib saja (sama seperti upstream), WAHA docker
(engine default / Baileys), systemd service.

**Spec:** [docs/superpowers/specs/2026-12-24-claude-pass-wa-design.md](../specs/2026-12-24-claude-pass-wa-design.md)

## Global Constraints

- Tanpa dependency Python eksternal. Hanya stdlib + modul upstream (`sources.py`).
- Kode radar upstream ada di akar repo ini. Semua modul baru ditambahkan di akar repo.
- Hanya status `valid` yang dikirim ke grup. `invalid` dan `unverified` tidak.
- React hanya untuk pengecekan ulang yang hasilnya `invalid`. Emoji `🔴`, sekali per link.
- Interval scan 60 detik; interval cek ulang 300 detik; batas umur entri 7 hari.
- Sumber lambat (`github`, `weir`, `reddit_oauth`, `searx`) tiap 300 detik.
- Env wajib: `WAHA_URL`, `WAHA_API_KEY`, `WAHA_SESSION`, `WAHA_GROUP_ID`.
- Semua waktu tampil di pesan pakai `Asia/Jakarta`, format `15:22 WIB`.
- Tidak ada notifier Telegram/Discord/GitHub issue. `ISSUE_FALLBACK=0`.

## Review Focus

- `sendText` timeout padahal WAHA sempat mengirim → jangan kirim dobel; cek `sent.json` sebelum kirim.
- `sent.json` / `pending.json` rusak atau terpotong (proses mati saat menulis) → jangan crash; log dan anggap kosong.
- `verify_code()` melempar exception / Cloudflare → `unverified`, jangan react.
- Link kedaluwarsa di antara verify dan send → pesan tetap terkirim; cek ulang 5 menit kemudian akan menyusulkan 🔴.
- Dua code sama muncul dari sumber berbeda dalam satu putaran → satu pesan saja.

---

### Task 1: Verifikasi radar di fork ini

**Files:** tidak ada perubahan — kode upstream sudah ada di akar repo.

**Interfaces:**
- Produces: `radar.run_scan(Namespace(dry_run, only, max_age)) -> int`, `radar.verify_code(code: str) -> str`.

- [ ] **Step 1:** Jalankan `python -m unittest -q`. Expected: semua test lulus.
- [ ] **Step 2:** Jalankan `python radar.py scan --dry-run --only hackernews`.
  Expected: exit 0, `[radar] dry run: no notifications, no state changes`.
- [ ] **Step 3:** Lanjut ke Task 2.

### Task 2: WAHA client

**Files:**
- Create: `wa.py`
- Test: `tests/test_wa.py`

**Interfaces:**
- Consumes: env `WAHA_URL`, `WAHA_API_KEY`, `WAHA_SESSION`, `WAHA_GROUP_ID`.
- Produces:
  - `send_text(text: str, chat_id: str | None = None, timeout: float = 20.0) -> str` — balik `message_id`
  - `add_reaction(message_id: str, emoji: str = "🔴") -> None`
  - `class WahaError(RuntimeError)`

- [ ] **Step 1: Write failing tests**

```python
def test_send_text_returns_id(monkeypatch):
    seen = {}
    def fake_http(url, method="GET", data=None, headers=None, timeout=20, retries=0):
        seen["url"], seen["body"] = url, json.loads(data)
        return b'{"id": "true_123@g.us_ABC"}'
    monkeypatch.setattr(wa.sources, "http_get", fake_http)
    assert wa.send_text("hi") == "true_123@g.us_ABC"
    assert seen["url"].endswith("/api/sendText")
    assert seen["body"]["chatId"] == "123@g.us"
    assert seen["body"]["session"] == "default"

def test_add_reaction_uses_put(monkeypatch):
    ...  # assert method == "PUT", url endswith /api/reaction, body has messageId + "🔴"

def test_send_text_raises_on_non_200(monkeypatch):
    ...  # http_get raises → wa.WahaError
```

- [ ] **Step 2:** Run `pytest tests/test_wa.py -v` → FAIL (module belum ada).
- [ ] **Step 3:** Implement `wa.py`: baca env di tiap panggilan (bukan import time),
  header `X-Api-Key`, kirim JSON via `radar/sources.py:http_get`, bungkus exception jadi `WahaError`.
- [ ] **Step 4:** Run test → PASS.
- [ ] **Step 5:** Commit `feat: add WAHA client`.

### Task 3: Message formatter

**Files:**
- Create: `wa_message.py`
- Test: `tests/test_wa_message.py`

**Interfaces:**
- Produces: `format_pass(code: str, sent_at: float) -> str`

- [ ] **Step 1: Write failing test**

```python
def test_format_pass_contains_link_and_time():
    ts = 1796467320  # 2026-12-24 15:22 WIB
    text = wa_message.format_pass("iEY23UC-PQ", ts)
    assert "https://claude.ai/referral/iEY23UC-PQ" in text
    assert "15:22 WIB" in text
    assert "🔴" in text and "*CLAUDE PASS" in text
```

- [ ] **Step 2:** Run test → FAIL.
- [ ] **Step 3:** Implement persis template di spec (tanpa baris sumber), pakai
  `zoneinfo.ZoneInfo("Asia/Jakarta")` dan `datetime.fromtimestamp(sent_at, tz)`.
- [ ] **Step 4:** Run test → PASS.
- [ ] **Step 5:** Commit `feat: add WhatsApp message template`.

### Task 4: State store

**Files:**
- Create: `wa_state.py`
- Test: `tests/test_wa_state.py`

**Interfaces:**
- Produces:
  - `load(path) -> dict` — file tidak ada / JSON rusak → `{}` (log warning)
  - `save(path, data: dict) -> None` — tulis atomik (tmp file + `os.replace`)
  - `SENT_PATH = "state/sent.json"`, `PENDING_PATH = "state/pending.json"`

- [ ] **Step 1: Write failing tests** untuk `load` (file hilang, JSON rusak, JSON valid)
  dan `save` (round-trip + tidak ada file `.tmp` tersisa).
- [ ] **Step 2:** Run test → FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run test → PASS.
- [ ] **Step 5:** Commit `feat: add atomic JSON state store`.

### Task 5: Wire WhatsApp notifier into radar

**Files:**
- Modify: `radar.py:409-420` (blok notifier)
- Create: `wa_notify.py`
- Test: `tests/test_wa_notify.py`

**Interfaces:**
- Consumes: `wa.send_text`, `wa_message.format_pass`, `wa_state`, `radar.verify_code`
- Produces: `send_fresh(codes: list[str], now: float) -> tuple[list[str], list[str]]`
  — balik `(terkirim, gagal)`. Yang gagal ditulis ke `PENDING_PATH`.

- [ ] **Step 1: Write failing tests:** (a) dua code valid → dua panggilan `send_text`,
  satu entri `sent.json` per code, `msg_id` benar; (b) `send_text` raise → code masuk
  `pending.json`, tidak masuk `sent.json`; (c) code yang sudah ada di `sent.json`
  tidak dikirim lagi.
- [ ] **Step 2:** Run test → FAIL.
- [ ] **Step 3:** Implement `send_fresh`; di `radar.py` ganti cabang Telegram/Discord
  dengan cabang `if env.get("WAHA_URL"):` yang memanggil `wa_notify.send_fresh`,
  `delivered` hanya `True` kalau `gagal` kosong.
- [ ] **Step 4:** Run test + `python -m unittest -q` → PASS.
- [ ] **Step 5:** Commit `feat: post valid links to WhatsApp group`.

### Task 6: Recheck and red react

**Files:**
- Create: `wa_recheck.py`
- Test: `tests/test_wa_recheck.py`

**Interfaces:**
- Consumes: `radar.verify_code`, `wa.add_reaction`, `wa_state`
- Produces: `recheck(now: float, sent: dict, verify=radar.verify_code, react=wa.add_reaction) -> dict`
  — mutasi `sent` in place, balik `sent`. Aturan:
  - `reacted=True` → lewati.
  - `now - sent_at > 7*86400` → hapus entri.
  - `now - last_checked_at < 300` → lewati.
  - `verify(code)`:
    - `"valid"` → `last_checked_at = now`
    - `"invalid"` → `react(msg_id)`; kalau sukses `reacted = True`; `last_checked_at = now`; catat `died_at = now`
    - `"unverified"` → `last_checked_at = now`

- [ ] **Step 1: Write failing tests:** (a) belum 300 s → tidak verify; (b) `invalid`
  → `add_reaction` dipanggil sekali dengan `🔴`, `reacted True`, dipanggil lagi di tick
  berikutnya tidak react lagi; (c) `unverified` → tidak react; (d) `valid` → tidak react;
  (e) umur > 7 hari → entri hilang; (f) `react` raise → `reacted` tetap `False`, dicoba lagi.
- [ ] **Step 2:** Run test → FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run test → PASS.
- [ ] **Step 5:** Commit `feat: recheck sent links and react red when dead`.

### Task 7: Pending drain + loop runner

**Files:**
- Create: `run_loop.py`
- Test: `tests/test_run_loop.py`

**Interfaces:**
- Consumes: `radar.run_scan`, `radar.verify_code`, `wa_recheck.recheck`, `wa_state`
- Produces: `tick(now: float) -> None` yang, berurutan:
  1. drain `pending.json`: entri umur > 30 menit dibuang; selain itu `verify_code(code)` →
     kalau `valid` dan belum ada di `sent.json`, `wa.send_text` → pindah ke `sent.json`,
     kalau tidak hapus dari pending.
  2. hitung sumber yang due: semua sumber kecuali `SLOW_SOURCES = {"github", "weir", "reddit_oauth", "searx"}`
     yang `now - last_run[src] < 300`; panggil
     `radar.run_scan(Namespace(dry_run=False, only=",".join(due), max_age=None))`,
     lalu update `last_run[src] = now` untuk sumber yang dipanggil, tersimpan di `state/loop.json`.
  3. `wa_recheck.recheck(now, sent)` lalu `wa_state.save`

  dan `main()` yang loop `tick`, tidur `SCAN_INTERVAL_SECONDS` (default 60), tangkap
  exception per tick supaya loop tidak mati.

- [ ] **Step 1: Write failing tests:** (a) pending berumur 31 menit dibuang; (b) pending
  valid dikirim lalu pindah ke `sent.json`; (c) `tick` memanggil `run_scan` sekali;
  (d) `github` tidak masuk `only` pada tick kedua dalam 300 detik; (e) `run_scan`
  melempar → `tick` tidak crash (exception ditangkap di `main`, bukan di `tick`).
- [ ] **Step 2:** Run test → FAIL.
- [ ] **Step 3:** Implement `run_loop.py`.
- [ ] **Step 4:** Run test → PASS.
- [ ] **Step 5:** Commit `feat: add loop runner with pending drain`.

### Task 8: Deploy files

**Files:**
- Create: `docker-compose.yml`, `.env.example`,
  `deploy/claude-pass-wa.service`, `README.md`

**Interfaces:**
- Produces: `docker compose up -d` menyalakan WAHA di `127.0.0.1:3000`;
  `systemctl enable --now claude-pass-wa` menjalankan loop.

- [ ] **Step 1:** Compose: image WAHA yang di-pin, `ports: 127.0.0.1:3000:3000`,
  volume `waha_sessions`, env `WHATSAPP_API_KEY`.
- [ ] **Step 2:** `.env.example`: semua variabel spec dengan nilai contoh.
- [ ] **Step 3:** Unit systemd: `WorkingDirectory`, `EnvironmentFile`, `ExecStart=/usr/bin/python3 run_loop.py`,
  `Restart=always`.
- [ ] **Step 4:** README: urutan setup — `docker compose up -d`, buka dashboard, scan QR,
  cari `WAHA_GROUP_ID` dari `/api/default/groups`, isi `.env`, `systemctl enable --now`.
- [ ] **Step 5:** Verifikasi manual: `curl -X POST $WAHA_URL/api/sendText` ke grup,
  expected pesan masuk; `python run_loop.py` satu tick, expected log tanpa traceback.
- [ ] **Step 6:** Commit `chore: add WAHA compose and systemd units`.
