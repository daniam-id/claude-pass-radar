"""Offline unit tests for the WhatsApp message template."""

from __future__ import annotations

import unittest

import wa_message


class MessageFormatTests(unittest.TestCase):
    TS = 1798100520  # 2026-12-24 15:22 WIB

    def test_format_pass_contains_link_and_time(self):
        text = wa_message.format_pass("iEY23UC-PQ", self.TS)
        self.assertIn("https://claude.ai/referral/iEY23UC-PQ", text)
        self.assertIn("15:22 WIB", text)
        self.assertIn("🔴", text)
        self.assertIn("*CLAUDE PASS", text)

    def test_format_pass_matches_spec_template(self):
        expected = (
            "🎁 *CLAUDE PASS — 7 HARI GRATIS*\n"
            "\n"
            "🔗 https://claude.ai/referral/iEY23UC-PQ\n"
            "\n"
            "🕐 Masuk 15:22 WIB\n"
            "\n"
            "_Cara klaim:_\n"
            "• Buka di browser incognito atau akun yang belum pernah Pro\n"
            "• Verifikasi kartu $0, batalkan sebelum hari ke-8\n"
            "\n"
            "⚡ Sekali pakai. Kalau link sudah mati nanti ada tanda 🔴."
        )
        self.assertEqual(wa_message.format_pass("iEY23UC-PQ", self.TS), expected)

    def test_format_pass_uses_jakarta_timezone(self):
        text = wa_message.format_pass("AbCdEf1234", 1798137000)  # 2026-12-25 01:30 WIB
        self.assertIn("01:30 WIB", text)


if __name__ == "__main__":
    unittest.main()
