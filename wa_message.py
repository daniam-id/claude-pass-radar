"""WhatsApp message template for Claude guest-pass links."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

WIB = ZoneInfo("Asia/Jakarta")


def format_pass(code: str, sent_at: float) -> str:
    when = datetime.fromtimestamp(sent_at, WIB).strftime("%H:%M")
    return (
        "🎁 *CLAUDE PASS — 7 HARI GRATIS*\n"
        "\n"
        f"🔗 https://claude.ai/referral/{code}\n"
        "\n"
        f"🕐 Masuk {when} WIB\n"
        "\n"
        "_Cara klaim:_\n"
        "• Buka di browser incognito atau akun yang belum pernah Pro\n"
        "• Verifikasi kartu $0, batalkan sebelum hari ke-8\n"
        "\n"
        "⚡ Sekali pakai. Kalau link sudah mati nanti ada tanda 🔴."
    )
