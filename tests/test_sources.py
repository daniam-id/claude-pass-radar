"""Offline unit tests for the sources in sources.py."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
import urllib.error
import urllib.parse
from email.utils import formatdate
from types import SimpleNamespace
from unittest.mock import patch

import run_loop
import sources
from extract import extract_codes


def embed_page(channel: str, mid: int, text: str, dt: str = "2026-12-22T06:13:57+00:00") -> str:
    return (
        f'<html><head><link rel="canonical" href="https://t.me/{channel}/{mid}"></head><body>'
        f'<div class="tgme_widget_message_text js-message_text" dir="auto">{text}</div>'
        f'<time datetime="{dt}" class="datetime">Dec 22</time>'
        "</body></html>"
    )


def fallback_page() -> str:
    return "<html><body><div>Post not found</div></body></html>"


def http_error(url: str, code: int = 404) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(url, code, "Not Found", {}, None)


class TelegramEmbedTests(unittest.TestCase):
    NOW = 1798100520.0

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state_path = os.path.join(self._tmp.name, "nested", "tg_state.json")
        patcher = patch.object(sources, "TG_STATE_PATH", self.state_path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _write_state(self, data) -> None:
        os.makedirs(os.path.dirname(self.state_path), exist_ok=True)
        with open(self.state_path, "w", encoding="utf-8") as fh:
            json.dump(data, fh)

    def _read_state(self) -> dict:
        with open(self.state_path, "r", encoding="utf-8") as fh:
            return json.load(fh)

    def test_skip_source_when_env_unset_or_empty(self):
        for env in ({}, {"TELEGRAM_EMBED_CHANNELS": ""}, {"TELEGRAM_EMBED_CHANNELS": "   "}):
            with self.assertRaises(sources.SkipSource):
                sources.fetch_telegram_embed(self.NOW, env)

    def test_cursor_advances_and_stops_on_http_error(self):
        calls = []

        def fake_get_text(url, **kwargs):
            calls.append((url, kwargs))
            if url.endswith("/191?embed=1"):
                return embed_page("chan", 191, 'pass <a href="https://claude.ai/referral/AbCdEf1234">link</a>')
            if url.endswith("/192?embed=1"):
                return embed_page("chan", 192, "second https://claude.ai/referral/QwErTy9876")
            raise http_error(url)

        with patch.object(sources, "get_text", side_effect=fake_get_text):
            items = sources.fetch_telegram_embed(self.NOW, {"TELEGRAM_EMBED_CHANNELS": "chan:190"})

        self.assertEqual([url for url, _ in calls], [
            "https://t.me/chan/191?embed=1",
            "https://t.me/chan/192?embed=1",
            "https://t.me/chan/193?embed=1",
        ])
        self.assertEqual(calls[0][1]["timeout"], 15)
        self.assertEqual(calls[0][1]["headers"]["Accept"], "text/html")
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0].source, "telegram_embed:chan")
        self.assertEqual(items[0].url, "https://t.me/chan/191")
        self.assertEqual(items[0].ts, sources.parse_iso("2026-12-22T06:13:57+00:00"))
        self.assertEqual(extract_codes(items[0].text), ["AbCdEf1234"])
        self.assertNotIn("<a", items[0].text)
        self.assertEqual(extract_codes(items[1].text), ["QwErTy9876"])
        self.assertEqual(self._read_state(), {"chan": 192})
        self.assertFalse(os.path.exists(self.state_path + ".tmp"))

    def test_existing_cursor_is_used_instead_of_start_id(self):
        self._write_state({"chan": 195})
        calls = []

        def fake_get_text(url, **kwargs):
            calls.append(url)
            if url.endswith("/196?embed=1"):
                return embed_page("chan", 196, "https://claude.ai/referral/AbCdEf1234")
            raise http_error(url)

        with patch.object(sources, "get_text", side_effect=fake_get_text):
            items = sources.fetch_telegram_embed(self.NOW, {"TELEGRAM_EMBED_CHANNELS": "chan:190"})

        self.assertEqual(calls, ["https://t.me/chan/196?embed=1", "https://t.me/chan/197?embed=1"])
        self.assertEqual(len(items), 1)
        self.assertEqual(self._read_state(), {"chan": 196})

    def test_fallback_page_continues_within_gap_and_breaks_after_six(self):
        calls = []

        def fake_get_text(url, **kwargs):
            calls.append(url)
            mid = int(url.split("/")[-1].split("?")[0])
            if mid in (192, 194):
                return embed_page("chan", mid, f"https://claude.ai/referral/AbCdEf{mid}xyz")
            return fallback_page()

        with patch.object(sources, "get_text", side_effect=fake_get_text):
            items = sources.fetch_telegram_embed(self.NOW, {"TELEGRAM_EMBED_CHANNELS": "chan:190"})

        mids = [int(url.split("/")[-1].split("?")[0]) for url in calls]
        self.assertEqual(mids, [191, 192, 193, 194, 195, 196, 197])
        self.assertEqual([item.url for item in items], ["https://t.me/chan/192", "https://t.me/chan/194"])
        self.assertEqual(self._read_state(), {"chan": 194})

    def test_corrupt_state_falls_back_to_start_id(self):
        os.makedirs(os.path.dirname(self.state_path), exist_ok=True)
        with open(self.state_path, "w", encoding="utf-8") as fh:
            fh.write("{not json")
        calls = []

        def fake_get_text(url, **kwargs):
            calls.append(url)
            if url.endswith("/191?embed=1"):
                return embed_page("chan", 191, "https://claude.ai/referral/AbCdEf1234")
            raise http_error(url)

        with patch.object(sources, "get_text", side_effect=fake_get_text):
            items = sources.fetch_telegram_embed(self.NOW, {"TELEGRAM_EMBED_CHANNELS": "chan:190"})

        self.assertEqual(calls[0], "https://t.me/chan/191?embed=1")
        self.assertEqual(len(items), 1)
        self.assertEqual(self._read_state(), {"chan": 191})

    def test_first_message_missing_returns_empty_and_keeps_cursor(self):
        self._write_state({"chan": 190})
        calls = []

        def fake_get_text(url, **kwargs):
            calls.append(url)
            return fallback_page()

        with patch.object(sources, "get_text", side_effect=fake_get_text):
            items = sources.fetch_telegram_embed(self.NOW, {"TELEGRAM_EMBED_CHANNELS": "chan:190"})

        self.assertEqual(items, [])
        self.assertEqual(len(calls), 7)
        self.assertEqual(self._read_state(), {"chan": 190})


class TcoResolutionTests(unittest.TestCase):
    NOW = 1798100520.0

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state_path = os.path.join(self._tmp.name, "tg_state.json")
        patcher = patch.object(sources, "TG_STATE_PATH", self.state_path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_tco_meta_refresh_resolves_to_code(self):
        tco_body = (
            b'<head><noscript><META http-equiv="refresh" '
            b'content="0;URL=https://claude.ai/referral/17x6yWGU4A"></noscript>'
            b'<title>https://claude.ai/referral/17x6yWGU4A</title></head>'
        )
        calls = []

        def fake_http_get(url, **kwargs):
            calls.append((url, kwargs))
            if url.startswith("https://t.me/"):
                return embed_page("chan", 191, "Langsung claim: https://t.co/V99I5SIelN").encode()
            if url == "https://t.co/V99I5SIelN":
                return tco_body
            raise http_error(url)

        with patch.object(sources, "http_get", side_effect=fake_http_get):
            items = sources.fetch_telegram_embed(self.NOW, {"TELEGRAM_EMBED_CHANNELS": "chan:190"})

        self.assertEqual(len(items), 1)
        self.assertEqual(extract_codes(items[0].text), ["17x6yWGU4A"])
        tco_calls = [(url, kwargs) for url, kwargs in calls if url.startswith("https://t.co/")]
        self.assertEqual(len(tco_calls), 1)
        self.assertEqual(tco_calls[0][1]["timeout"], 10)
        self.assertIn("Mozilla/5.0", tco_calls[0][1]["headers"]["User-Agent"])

    def test_tco_location_replace_resolves_to_code(self):
        tco_body = (
            b'<script>window.opener = null; '
            b'location.replace("https:\\/\\/claude.ai\\/referral\\/QwErTy9876")</script>'
        )

        def fake_http_get(url, **kwargs):
            if url.startswith("https://t.me/"):
                return embed_page("chan", 191, "claim https://t.co/AbCdEf1234").encode()
            if url == "https://t.co/AbCdEf1234":
                return tco_body
            raise http_error(url)

        with patch.object(sources, "http_get", side_effect=fake_http_get):
            items = sources.fetch_telegram_embed(self.NOW, {"TELEGRAM_EMBED_CHANNELS": "chan:190"})

        self.assertEqual(len(items), 1)
        self.assertEqual(extract_codes(items[0].text), ["QwErTy9876"])

    def test_tco_failure_leaves_item_unchanged(self):
        def fake_http_get(url, **kwargs):
            if url.startswith("https://t.me/"):
                return embed_page("chan", 191, "Langsung claim: https://t.co/V99I5SIelN").encode()
            if url == "https://t.co/V99I5SIelN":
                raise RuntimeError("boom")
            raise http_error(url)

        with patch.object(sources, "http_get", side_effect=fake_http_get):
            items = sources.fetch_telegram_embed(self.NOW, {"TELEGRAM_EMBED_CHANNELS": "chan:190"})

        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].text, "Langsung claim: https://t.co/V99I5SIelN")
        self.assertEqual(extract_codes(items[0].text), [])

    def test_tco_resolution_capped_per_scan(self):
        tco_calls = []

        def fake_http_get(url, **kwargs):
            if url.startswith("https://t.me/"):
                mid = int(url.split("/")[-1].split("?")[0])
                if mid > 202:
                    return fallback_page().encode()
                return embed_page("chan", mid, f"claim https://t.co/tok{mid}").encode()
            if url.startswith("https://t.co/"):
                tco_calls.append(url)
                token = url.rsplit("/", 1)[-1]
                code = f"AbCdEf{token[-2:]}"
                return (
                    f'<META http-equiv="refresh" content="0;URL=https://claude.ai/referral/{code}">'
                ).encode()
            raise http_error(url)

        with patch.object(sources, "http_get", side_effect=fake_http_get):
            items = sources.fetch_telegram_embed(self.NOW, {"TELEGRAM_EMBED_CHANNELS": "chan:190"})

        self.assertEqual(len(tco_calls), 10)
        self.assertEqual(len(items), 12)
        self.assertEqual(len([item for item in items if extract_codes(item.text)]), 10)

    def test_tco_deduped_per_scan(self):
        tco_calls = []

        def fake_http_get(url, **kwargs):
            if url.endswith("/191?embed=1"):
                return embed_page("chan", 191, "claim https://t.co/V99I5SIelN").encode()
            if url.endswith("/192?embed=1"):
                return embed_page("chan", 192, "again https://t.co/V99I5SIelN").encode()
            if url == "https://t.co/V99I5SIelN":
                tco_calls.append(url)
                return b'<META http-equiv="refresh" content="0;URL=https://claude.ai/referral/17x6yWGU4A">'
            raise http_error(url)

        with patch.object(sources, "http_get", side_effect=fake_http_get):
            items = sources.fetch_telegram_embed(self.NOW, {"TELEGRAM_EMBED_CHANNELS": "chan:190"})

        self.assertEqual(len(tco_calls), 1)
        self.assertEqual(len(items), 2)
        self.assertEqual(extract_codes(items[0].text), ["17x6yWGU4A"])
        self.assertEqual(extract_codes(items[1].text), ["17x6yWGU4A"])

    def test_telegram_source_resolves_tco(self):
        page = (
            '<div class="tgme_widget_message " data-post="chan/191">'
            '<div class="tgme_widget_message_text js-message_text">'
            "claim https://t.co/V99I5SIelN</div>"
            '<time datetime="2026-12-22T06:13:57+00:00">Dec 22</time></div>'
        )

        def fake_http_get(url, **kwargs):
            if url == "https://t.me/s/chan":
                return page.encode()
            if url == "https://t.co/V99I5SIelN":
                return b'<META http-equiv="refresh" content="0;URL=https://claude.ai/referral/17x6yWGU4A">'
            raise http_error(url)

        with patch.object(sources, "http_get", side_effect=fake_http_get):
            items = sources.fetch_telegram(self.NOW, {"TELEGRAM_CHANNELS": "chan"})

        self.assertEqual(len(items), 1)
        self.assertEqual(extract_codes(items[0].text), ["17x6yWGU4A"])


class BingTests(unittest.TestCase):
    NOW = 1798100520.0
    RSS = """<?xml version="1.0" encoding="utf-8" ?>
    <rss version="2.0"><channel><title>Bing</title>
    <item>
      <title>Free &amp; pass</title>
      <link>https://www.instagram.com/p/abc/</link>
      <description>&lt;p&gt;Grab https://claude.ai/referral/AbCdEf1234 now&lt;/p&gt;</description>
      <pubDate>Sat, 26 Dec 2026 23:51:00 GMT</pubDate>
    </item>
    <item>
      <title>No link</title>
      <link>https://example.com/post</link>
      <description>nothing here</description>
      <pubDate>Sat, 26 Dec 2026 23:00:00 GMT</pubDate>
    </item>
    </channel></rss>"""

    def setUp(self):
        patcher = patch.object(sources, "_BING_FETCHED_URLS", set())
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_parse_bing_rss(self):
        items = sources.parse_bing_rss(self.RSS)
        self.assertEqual(len(items), 2)
        first = items[0]
        self.assertEqual(first.source, "bing")
        self.assertEqual(first.url, "https://www.instagram.com/p/abc/")
        self.assertEqual(first.ts, sources.parse_date("Sat, 26 Dec 2026 23:51:00 GMT"))
        self.assertIn("Free & pass", first.text)
        self.assertNotIn("<p>", first.text)
        self.assertEqual(extract_codes(first.text), ["AbCdEf1234"])
        self.assertEqual(items[1].ts, sources.parse_date("Sat, 26 Dec 2026 23:00:00 GMT"))

    def test_parse_bing_rss_malformed_returns_empty(self):
        self.assertEqual(sources.parse_bing_rss("not xml"), [])

    def test_fetch_bing_queries_and_headers(self):
        calls = []

        def fake_get_text(url, **kwargs):
            calls.append((url, kwargs))
            return self.RSS

        with patch.object(sources, "get_text", side_effect=fake_get_text):
            items = sources.fetch_bing(self.NOW, {})

        rss_calls = [(url, kwargs) for url, kwargs in calls if kwargs["headers"]["Accept"] == "application/rss+xml"]
        page_calls = [(url, kwargs) for url, kwargs in calls if kwargs["headers"]["Accept"] == "text/html"]
        self.assertEqual(len(rss_calls), 16)
        queries = []
        for url, kwargs in rss_calls:
            parsed = urllib.parse.urlparse(url)
            self.assertEqual(parsed.netloc, "www.bing.com")
            self.assertEqual(parsed.path, "/search")
            params = urllib.parse.parse_qs(parsed.query)
            self.assertEqual(params["format"], ["rss"])
            self.assertEqual(params["count"], ["50"])
            queries.append(params["q"][0])
        self.assertEqual(queries[0], '"claude.ai/referral"')
        for site in ("instagram.com", "x.com", "twitter.com", "threads.net", "tiktok.com", "facebook.com"):
            self.assertIn(f'"claude.ai/referral" site:{site}', queries)
        for query in (
            '"claude.ai/referral/"',
            '"claude.ai/referral" guest pass',
            '"claude.ai/referral" claude code',
            "claude guest pass referral",
            "claude.ai referral free week",
            "site:t.me claude guest pass",
            'site:reddit.com "claude.ai/referral"',
            'site:medium.com "claude.ai/referral"',
            'site:github.com "claude.ai/referral"',
        ):
            self.assertIn(query, queries)
        self.assertEqual({url for url, _ in page_calls}, {"https://www.instagram.com/p/abc/", "https://example.com/post"})
        for _url, kwargs in page_calls:
            self.assertEqual(kwargs["retries"], 0)
            self.assertEqual(kwargs["timeout"], 10)
        self.assertEqual(len(items), 34)
        self.assertTrue(all(item.source == "bing" for item in items))
        page_items = [item for item in items if item.ts == self.NOW]
        self.assertEqual(len(page_items), 2)
        self.assertEqual(extract_codes(page_items[0].text), ["AbCdEf1234"])

    def test_fetch_bing_partial_failure_keeps_items(self):
        def fake_get_text(url, **kwargs):
            if "instagram" in url:
                raise RuntimeError("boom")
            return self.RSS

        with patch.object(sources, "get_text", side_effect=fake_get_text):
            items = sources.fetch_bing(self.NOW, {})
        self.assertEqual(len(items), 31)

    def test_fetch_bing_all_fail_raises(self):
        with patch.object(sources, "get_text", side_effect=RuntimeError("down")):
            with self.assertRaises(RuntimeError):
                sources.fetch_bing(self.NOW, {})

    def test_fetch_bing_rewrites_telegram_links_and_fetches_page(self):
        rss = """<?xml version="1.0" encoding="utf-8" ?>
        <rss version="2.0"><channel><title>Bing</title>
        <item>
          <title>Telegram post</title>
          <link>https://t.me/chan/191</link>
          <description>no code in description</description>
          <pubDate>Sat, 26 Dec 2026 23:51:00 GMT</pubDate>
        </item>
        </channel></rss>"""
        calls = []

        def fake_get_text(url, **kwargs):
            calls.append(url)
            if url.startswith("https://www.bing.com/"):
                return rss
            if url == "https://t.me/s/chan":
                return '<div class="tgme_widget_message_text">https://claude.ai/referral/AbCdEf1234</div>'
            raise http_error(url)

        with patch.object(sources, "get_text", side_effect=fake_get_text):
            items = sources.fetch_bing(self.NOW, {})

        self.assertIn("https://t.me/s/chan", calls)
        self.assertNotIn("https://t.me/chan/191", calls)
        page_items = [item for item in items if item.ts == self.NOW]
        self.assertEqual(len(page_items), 1)
        self.assertEqual(page_items[0].url, "https://t.me/chan/191")
        self.assertEqual(extract_codes(page_items[0].text), ["AbCdEf1234"])

    def test_fetch_bing_page_fetch_cap_and_seen_set(self):
        links = "\n".join(
            f"""<item><title>p{i}</title><link>https://example.com/p{i}</link>
            <description>none</description></item>"""
            for i in range(8)
        )
        rss = f'<?xml version="1.0"?><rss version="2.0"><channel>{links}</channel></rss>'
        page_calls = []

        def fake_get_text(url, **kwargs):
            if url.startswith("https://www.bing.com/"):
                return rss
            page_calls.append(url)
            return "<html>https://claude.ai/referral/AbCdEf1234</html>"

        with patch.object(sources, "get_text", side_effect=fake_get_text):
            sources.fetch_bing(self.NOW, {})
            first = list(page_calls)
            page_calls.clear()
            sources.fetch_bing(self.NOW, {})
            second = list(page_calls)

        self.assertEqual(len(first), sources.BING_FETCH_LIMIT)
        self.assertEqual(len(set(first)), sources.BING_FETCH_LIMIT)
        self.assertEqual(len(second), 3)
        self.assertEqual(set(first) | set(second), {f"https://example.com/p{i}" for i in range(8)})
        page_calls.clear()
        with patch.object(sources, "get_text", side_effect=fake_get_text):
            sources.fetch_bing(self.NOW, {})
        self.assertEqual(page_calls, [])


class YoutubeTests(unittest.TestCase):
    NOW = 1798100520.0

    def test_parse_youtube_page_raw_html_link(self):
        page = "<html><body><div>Free pass https://claude.ai/referral/AbCdEf1234 here</div></body></html>"
        items = sources.parse_youtube_page(page)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].source, "youtube")
        self.assertIsNone(items[0].ts)
        self.assertEqual(items[0].url, sources.YOUTUBE_SEARCH_URL)
        self.assertEqual(extract_codes(items[0].text), ["AbCdEf1234"])

    def test_parse_youtube_page_ytinitialdata(self):
        data = {
            "contents": {
                "twoColumnSearchResultsRenderer": {
                    "primaryContents": {
                        "sectionListRenderer": {
                            "contents": [
                                {
                                    "itemSectionRenderer": {
                                        "contents": [
                                            {
                                                "videoRenderer": {
                                                    "videoId": "abc123",
                                                    "title": {"runs": [{"text": "Free Claude Pro guest pass"}]},
                                                    "detailedMetadataSnippets": [
                                                        {
                                                            "snippetText": {
                                                                "runs": [
                                                                    {
                                                                        "text": "claim at https://claude.ai/referral/QwErTy9876 now"
                                                                    }
                                                                ]
                                                            }
                                                        }
                                                    ],
                                                }
                                            }
                                        ]
                                    }
                                }
                            ]
                        }
                    }
                }
            }
        }
        page = f"<html><script>var ytInitialData = {json.dumps(data)};</script></html>"
        items = sources.parse_youtube_page(page)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].source, "youtube")
        self.assertIsNone(items[0].ts)
        self.assertEqual(items[0].url, "https://www.youtube.com/watch?v=abc123")
        self.assertEqual(extract_codes(items[0].text), ["QwErTy9876"])
        self.assertIn("Free Claude Pro guest pass", items[0].text)

    def test_parse_youtube_page_no_links(self):
        self.assertEqual(sources.parse_youtube_page("<html><body>nothing</body></html>"), [])

    def test_fetch_youtube_url_and_headers(self):
        calls = []

        def fake_get_text(url, **kwargs):
            calls.append((url, kwargs))
            return "<html><body>https://claude.ai/referral/AbCdEf1234</body></html>"

        with patch.object(sources, "get_text", side_effect=fake_get_text):
            items = sources.fetch_youtube(self.NOW, {})

        self.assertEqual(len(calls), 1)
        url, kwargs = calls[0]
        self.assertEqual(
            url,
            "https://www.youtube.com/results?search_query=claude+pro+guest+pass+referral&sp=CAI%3D",
        )
        self.assertEqual(kwargs["headers"]["Accept"], "text/html")
        self.assertEqual(len(items), 1)
        self.assertEqual(extract_codes(items[0].text), ["AbCdEf1234"])


class ExaTests(unittest.TestCase):
    NOW = 1798100520.0
    KEYS = {"EXA_API_KEYS": "key-one,key-two,key-three"}

    def setUp(self):
        patcher = patch.object(sources, "_exa_key_index", 0)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _response(self):
        return {
            "results": [
                {
                    "title": "Free Claude Pro guest pass",
                    "text": "claim https://claude.ai/referral/eNYseUdkEQ now",
                    "publishedDate": "2026-12-24T07:00:00.000Z",
                    "url": "https://www.threads.com/@someone/post/abc",
                },
                {
                    "title": "",
                    "text": "",
                    "publishedDate": "2026-12-24T06:00:00.000Z",
                    "url": "https://example.com/empty",
                },
            ]
        }

    def test_skip_source_when_no_keys(self):
        for env in ({}, {"EXA_API_KEYS": ""}, {"EXA_API_KEYS": "  ,  "}):
            with self.assertRaises(sources.SkipSource):
                sources.fetch_exa(self.NOW, env)

    def test_fetch_exa_request_and_parse(self):
        calls = []

        def fake_get_json(url, **kwargs):
            calls.append((url, kwargs))
            return self._response()

        with patch.object(sources, "get_json", side_effect=fake_get_json):
            items = sources.fetch_exa(self.NOW, self.KEYS)

        self.assertEqual(len(calls), 1)
        url, kwargs = calls[0]
        self.assertEqual(url, "https://api.exa.ai/search")
        self.assertEqual(kwargs["method"], "POST")
        self.assertEqual(kwargs["retries"], 0)
        self.assertEqual(kwargs["headers"]["x-api-key"], "key-one")
        self.assertEqual(kwargs["headers"]["Content-Type"], "application/json")
        body = json.loads(kwargs["data"].decode("utf-8"))
        self.assertEqual(body["query"], '"claude.ai/referral"')
        self.assertEqual(body["numResults"], 20)
        self.assertEqual(body["type"], "keyword")
        self.assertEqual(body["startPublishedDate"], "2026-12-24T05:22:00Z")
        self.assertEqual(body["contents"], {"text": {"maxCharacters": 2000}})
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item.source, "exa")
        self.assertEqual(
            item.text,
            "Free Claude Pro guest pass\nclaim https://claude.ai/referral/eNYseUdkEQ now",
        )
        self.assertEqual(item.ts, sources.parse_iso("2026-12-24T07:00:00.000Z"))
        self.assertEqual(item.url, "https://www.threads.com/@someone/post/abc")
        self.assertEqual(extract_codes(item.text), ["eNYseUdkEQ"])

    def test_window_env_respected(self):
        bodies = []

        def fake_get_json(url, **kwargs):
            bodies.append(json.loads(kwargs["data"].decode("utf-8")))
            return {"results": []}

        with patch.object(sources, "get_json", side_effect=fake_get_json):
            sources.fetch_exa(self.NOW, {"EXA_API_KEYS": "k", "EXA_WINDOW_MINUTES": "60"})
        self.assertEqual(bodies[0]["startPublishedDate"], "2026-12-24T07:22:00Z")

    def test_key_rotation_on_429_and_402(self):
        calls = []

        def fake_get_json(url, **kwargs):
            key = kwargs["headers"]["x-api-key"]
            calls.append(key)
            if key == "key-one":
                raise http_error(url, 429)
            if key == "key-two":
                raise http_error(url, 402)
            return self._response()

        with patch.object(sources, "get_json", side_effect=fake_get_json):
            items = sources.fetch_exa(self.NOW, self.KEYS)
        self.assertEqual(calls, ["key-one", "key-two", "key-three"])
        self.assertEqual(len(items), 1)

    def test_round_robin_across_consecutive_scans(self):
        calls = []

        def fake_get_json(url, **kwargs):
            calls.append(kwargs["headers"]["x-api-key"])
            return {"results": []}

        with patch.object(sources, "get_json", side_effect=fake_get_json):
            for _ in range(4):
                sources.fetch_exa(self.NOW, self.KEYS)
        self.assertEqual(calls, ["key-one", "key-two", "key-three", "key-one"])

    def test_all_keys_rate_limited_raises_runtime_error(self):
        calls = []

        def fake_get_json(url, **kwargs):
            calls.append(kwargs["headers"]["x-api-key"])
            raise http_error(url, 429)

        with patch.object(sources, "get_json", side_effect=fake_get_json):
            with self.assertRaises(RuntimeError) as ctx:
                sources.fetch_exa(self.NOW, self.KEYS)
        self.assertEqual(calls, ["key-one", "key-two", "key-three"])
        self.assertIn("429", str(ctx.exception))

    def test_other_http_error_propagates_without_rotating(self):
        calls = []

        def fake_get_json(url, **kwargs):
            calls.append(kwargs["headers"]["x-api-key"])
            raise http_error(url, 500)

        with patch.object(sources, "get_json", side_effect=fake_get_json):
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                sources.fetch_exa(self.NOW, self.KEYS)
        ctx.exception.close()
        self.assertEqual(calls, ["key-one"])

    def test_single_exa_api_key_fallback(self):
        calls = []

        def fake_get_json(url, **kwargs):
            calls.append(kwargs["headers"]["x-api-key"])
            return {"results": []}

        with patch.object(sources, "get_json", side_effect=fake_get_json):
            sources.fetch_exa(self.NOW, {"EXA_API_KEY": "solo"})
        self.assertEqual(calls, ["solo"])


class GithubTests(unittest.TestCase):
    NOW = 1798100520.0

    def setUp(self):
        for patcher in (
            patch.object(sources, "_GH_TOKEN", None),
            patch.object(sources.time, "sleep"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_fetch_github_queries_comments_and_token(self):
        calls = []

        def fake_get_json(url, **kwargs):
            calls.append((url, kwargs))
            if "/search/issues?" in url:
                return {
                    "items": [
                        {
                            "title": "Free pass",
                            "body": "https://claude.ai/referral/AbCdEf1234",
                            "created_at": "2026-12-24T08:00:00Z",
                            "html_url": "https://github.com/a/b/issues/1",
                            "user": {"login": "alice"},
                            "comments": 1,
                            "comments_url": "https://api.github.com/repos/a/b/issues/1/comments",
                        }
                    ]
                }
            if url.startswith("https://api.github.com/repos/a/b/issues/1/comments"):
                return [
                    {
                        "body": "reply https://claude.ai/referral/QwErTy9876",
                        "created_at": "2026-12-24T09:00:00Z",
                        "html_url": "https://github.com/a/b/issues/1#issuecomment-2",
                        "user": {"login": "bob"},
                    }
                ]
            raise http_error(url)

        with patch.object(sources, "get_json", side_effect=fake_get_json):
            items = sources.fetch_github(self.NOW, {"GITHUB_TOKEN": "tok"})

        search_calls = [(u, k) for u, k in calls if "/search/issues?" in u]
        comment_calls = [(u, k) for u, k in calls if "/comments" in u]
        self.assertEqual(len(search_calls), 3)
        queries = [
            urllib.parse.parse_qs(urllib.parse.urlparse(u).query)["q"][0]
            for u, _ in search_calls
        ]
        self.assertEqual(queries, list(sources.GITHUB_ISSUE_QUERIES))
        self.assertIn("claude.ai/referral guest pass", queries)
        for _u, kwargs in search_calls:
            self.assertEqual(kwargs["headers"]["Authorization"], "Bearer tok")
            self.assertEqual(kwargs["headers"]["Accept"], "application/vnd.github+json")
        self.assertEqual(len(comment_calls), 1)
        self.assertEqual(comment_calls[0][0], "https://api.github.com/repos/a/b/issues/1/comments?per_page=100")
        self.assertEqual(len(items), 4)
        comment_item = next(item for item in items if "#issuecomment" in item.url)
        self.assertEqual(comment_item.source, "github")
        self.assertEqual(extract_codes(comment_item.text), ["QwErTy9876"])
        self.assertEqual(comment_item.ts, sources.parse_iso("2026-12-24T09:00:00Z"))
        self.assertEqual(comment_item.url, "https://github.com/a/b/issues/1#issuecomment-2")
        self.assertEqual(comment_item.author, "bob")

    def test_fetch_github_comment_cap(self):
        issues = [
            {
                "title": f"issue {i}",
                "body": "post",
                "created_at": "2026-12-24T08:00:00Z",
                "html_url": f"https://github.com/a/b/issues/{i}",
                "user": {"login": "u"},
                "comments": 1,
                "comments_url": f"https://api.github.com/repos/a/b/issues/{i}/comments",
            }
            for i in range(45)
        ]
        comment_calls = []

        def fake_get_json(url, **kwargs):
            if "/search/issues?" in url:
                query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["q"][0]
                return {"items": issues if query == sources.GITHUB_ISSUE_QUERIES[0] else []}
            comment_calls.append(url)
            return [{"body": "reply", "created_at": "2026-12-24T09:00:00Z", "html_url": "", "user": {"login": "x"}}]

        with patch.object(sources, "get_json", side_effect=fake_get_json):
            items = sources.fetch_github(self.NOW, {"GITHUB_TOKEN": "tok"})

        self.assertEqual(len(comment_calls), 40)
        self.assertEqual(len(items), 85)

    def test_fetch_github_token_fallback_to_gh_cli(self):
        calls = []

        def fake_get_json(url, **kwargs):
            calls.append((url, kwargs))
            return {"items": []}

        proc = SimpleNamespace(returncode=0, stdout="gh-token\n", stderr="")
        with patch.object(sources.shutil, "which", return_value="/usr/bin/gh"), patch.object(
            sources.subprocess, "run", return_value=proc
        ) as run, patch.object(sources, "get_json", side_effect=fake_get_json):
            items = sources.fetch_github(self.NOW, {})

        self.assertEqual(items, [])
        run.assert_called_once_with(["/usr/bin/gh", "auth", "token"], capture_output=True, text=True, timeout=15)
        self.assertEqual(calls[0][1]["headers"]["Authorization"], "Bearer gh-token")

    def test_gh_binary_falls_back_to_home_local_bin(self):
        local = os.path.expanduser("~/.local/bin/gh")
        proc = SimpleNamespace(returncode=0, stdout="gh-token\n", stderr="")

        def fake_isfile(path):
            return path == local

        with patch.object(sources.shutil, "which", return_value=None), patch.object(
            sources.os.path, "isfile", side_effect=fake_isfile
        ), patch.object(sources.os, "access", return_value=True), patch.object(
            sources.subprocess, "run", return_value=proc
        ) as run, patch.object(sources, "get_json", return_value={"items": []}):
            sources.fetch_github(self.NOW, {})

        run.assert_called_once_with([local, "auth", "token"], capture_output=True, text=True, timeout=15)

    def test_fetch_github_without_token_uses_unauthenticated_headers(self):
        calls = []
        issue = {
            "title": "Free pass",
            "body": "https://claude.ai/referral/AbCdEf1234",
            "created_at": "2026-12-24T08:00:00Z",
            "html_url": "https://github.com/a/b/issues/1",
            "user": {"login": "alice"},
            "comments": 1,
            "comments_url": "https://api.github.com/repos/a/b/issues/1/comments",
        }

        def fake_get_json(url, **kwargs):
            calls.append((url, kwargs))
            return {"items": [issue]}

        with patch.object(sources.subprocess, "run", side_effect=FileNotFoundError), patch.object(
            sources, "get_json", side_effect=fake_get_json
        ):
            items = sources.fetch_github(self.NOW, {})
        self.assertEqual(len(calls), 3)
        self.assertTrue(all("/comments" not in url for url, _ in calls))
        self.assertNotIn("Authorization", calls[0][1]["headers"])
        self.assertEqual(len(items), 3)

    def test_fetch_github_rate_limit_stops_search_loop(self):
        calls = []

        def fake_get_json(url, **kwargs):
            calls.append(url)
            raise http_error(url, 403)

        with patch.object(sources, "get_json", side_effect=fake_get_json):
            with self.assertRaises(RuntimeError):
                sources.fetch_github(self.NOW, {"GITHUB_TOKEN": "tok"})
        self.assertEqual(len(calls), 1)


class GithubCodeTests(unittest.TestCase):
    NOW = 1798100520.0

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.seen_path = os.path.join(self._tmp.name, "seen.json")
        for patcher in (
            patch.object(sources, "_GH_TOKEN", None),
            patch.object(sources.time, "sleep"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _result(self, repo="owner/repo", path="dir/README.md", fragment="link https://claude.ai/referral/AbCdEf1234"):
        return {
            "repository": {"full_name": repo},
            "path": path,
            "html_url": f"https://github.com/{repo}/blob/HEAD/{path}",
            "text_matches": [{"fragment": fragment}],
        }

    def test_no_token_returns_empty_quietly(self):
        proc = SimpleNamespace(returncode=1, stdout="", stderr="")
        with patch.object(sources.subprocess, "run", return_value=proc), patch.object(
            sources, "get_json"
        ) as get_json:
            items = sources.fetch_github_code(self.NOW, {})
        self.assertEqual(items, [])
        get_json.assert_not_called()

    def test_search_and_raw_extract_codes(self):
        search_calls = []
        raw_calls = []

        def fake_get_json(url, **kwargs):
            search_calls.append((url, kwargs))
            return {"items": [self._result()]}

        def fake_get_text(url, **kwargs):
            raw_calls.append((url, kwargs))
            return "more https://claude.ai/referral/QwErTy9876"

        env = {"GITHUB_TOKEN": "tok", "STATE_PATH": self.seen_path}
        with patch.object(sources, "get_json", side_effect=fake_get_json), patch.object(
            sources, "get_text", side_effect=fake_get_text
        ):
            items = sources.fetch_github_code(self.NOW, env)

        self.assertEqual(len(search_calls), 4)
        queries = []
        for url, kwargs in search_calls:
            parsed = urllib.parse.urlparse(url)
            self.assertEqual(parsed.netloc, "api.github.com")
            self.assertEqual(parsed.path, "/search/code")
            queries.append(urllib.parse.parse_qs(parsed.query)["q"][0])
            self.assertEqual(kwargs["headers"]["Accept"], "application/vnd.github.text-match+json")
            self.assertEqual(kwargs["headers"]["Authorization"], "Bearer tok")
        self.assertEqual(queries, list(sources.GITHUB_CODE_QUERIES))
        self.assertNotIn("claude_invite_contest", queries)
        self.assertEqual(len(raw_calls), 1)
        raw_url, raw_kwargs = raw_calls[0]
        self.assertEqual(raw_url, "https://raw.githubusercontent.com/owner/repo/HEAD/dir/README.md")
        self.assertEqual(raw_kwargs["retries"], 0)
        self.assertEqual(len(items), 4)
        first = items[0]
        self.assertEqual(first.source, "github_code")
        self.assertEqual(first.ts, self.NOW)
        self.assertEqual(first.url, "https://github.com/owner/repo/blob/HEAD/dir/README.md")
        self.assertEqual(extract_codes(first.text), ["AbCdEf1234", "QwErTy9876"])

    def test_skip_raw_when_fragment_codes_seen(self):
        with open(self.seen_path, "w", encoding="utf-8") as fh:
            json.dump({"seen": {"AbCdEf1234": {"detected_at_ts": 1}}}, fh)
        env = {"GITHUB_TOKEN": "tok", "STATE_PATH": self.seen_path}

        def fake_get_json(url, **kwargs):
            query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["q"][0]
            return {"items": [self._result()] if query == sources.GITHUB_CODE_QUERIES[0] else []}

        with patch.object(sources, "get_json", side_effect=fake_get_json), patch.object(
            sources, "get_text"
        ) as get_text:
            items = sources.fetch_github_code(self.NOW, env)

        get_text.assert_not_called()
        self.assertEqual(len(items), 1)
        self.assertEqual(extract_codes(items[0].text), ["AbCdEf1234"])

    def test_raw_fetch_cap(self):
        raw_calls = []

        def fake_get_json(url, **kwargs):
            query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["q"][0]
            qi = sources.GITHUB_CODE_QUERIES.index(query)
            results = [
                self._result(repo=f"owner/q{qi}-repo{i}", path=f"README{i}.md", fragment="")
                for i in range(60)
            ]
            return {"items": results}

        def fake_get_text(url, **kwargs):
            raw_calls.append(url)
            return "nothing"

        env = {"GITHUB_TOKEN": "tok", "STATE_PATH": self.seen_path}
        with patch.object(sources, "get_json", side_effect=fake_get_json), patch.object(
            sources, "get_text", side_effect=fake_get_text
        ):
            items = sources.fetch_github_code(self.NOW, env)

        self.assertEqual(len(raw_calls), sources.GITHUB_CODE_RAW_LIMIT)
        self.assertEqual(len(set(raw_calls)), sources.GITHUB_CODE_RAW_LIMIT)
        self.assertEqual(items, [])

    def test_item_code_cap(self):
        codes = [f"AbCdEf{i:04d}" for i in range(40)]
        raw_body = "\n".join(f"https://claude.ai/referral/{code}" for code in codes)
        results = [self._result(fragment="")]

        def fake_get_json(url, **kwargs):
            query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["q"][0]
            return {"items": results if query == sources.GITHUB_CODE_QUERIES[0] else []}

        env = {"GITHUB_TOKEN": "tok", "STATE_PATH": self.seen_path}
        with patch.object(sources, "get_json", side_effect=fake_get_json), patch.object(
            sources, "get_text", return_value=raw_body
        ):
            items = sources.fetch_github_code(self.NOW, env)

        self.assertEqual(len(items), 1)
        self.assertGreaterEqual(len(extract_codes(items[0].text)), 30)
        self.assertLessEqual(len(extract_codes(items[0].text)), 35)

    def test_rate_limit_stops_search_loop(self):
        calls = []

        def fake_get_json(url, **kwargs):
            calls.append(url)
            raise http_error(url, 403)

        with patch.object(sources, "get_json", side_effect=fake_get_json):
            with self.assertRaises(RuntimeError):
                sources.fetch_github_code(self.NOW, {"GITHUB_TOKEN": "tok", "STATE_PATH": self.seen_path})
        self.assertEqual(len(calls), 1)


class DiscourseTests(unittest.TestCase):
    NOW = 1798100520.0

    def setUp(self):
        patcher = patch.object(sources.time, "sleep")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_fetch_discourse_search_latest_and_topics(self):
        calls = []

        def fake_get_json(url, **kwargs):
            calls.append(url)
            parsed = urllib.parse.urlparse(url)
            qs = urllib.parse.parse_qs(parsed.query)
            if parsed.path == "/search.json":
                if (
                    parsed.netloc == "forum.referralcodes.com"
                    and qs.get("q") == ["claude.ai/referral"]
                    and qs.get("page") == ["1"]
                ):
                    return {"topics": [{"id": 5507, "title": "Free week"}]}
                return {"topics": []}
            if parsed.path == "/latest.json":
                if parsed.netloc == "community.wappler.io":
                    return {
                        "topics": [
                            {"id": 65339, "title": "Free Claude Guest Passes"},
                            {"id": 9, "title": "Unrelated topic"},
                        ]
                    }
                return {"topics": []}
            if parsed.netloc == "forum.referralcodes.com" and parsed.path == "/t/5507.json":
                return {
                    "title": "Free week",
                    "slug": "free-week",
                    "post_stream": {
                        "posts": [
                            {"cooked": '<p>claim <a href="https://claude.ai/referral/AbCdEf1234">here</a></p>'}
                        ]
                    },
                    "details": {"created_by": {"username": "alice"}},
                }
            if parsed.netloc == "community.wappler.io" and parsed.path == "/t/65339.json":
                return {
                    "title": "Free Claude Guest Passes",
                    "slug": "passes",
                    "post_stream": {"posts": [{"cooked": "<p>https://claude.ai/referral/QwErTy9876</p>"}]},
                }
            raise http_error(url)

        with patch.object(sources, "get_json", side_effect=fake_get_json):
            items = sources.fetch_discourse(self.NOW, {})

        self.assertEqual(len(items), 2)
        by_source = {item.source: item for item in items}
        forum = by_source["discourse:forum.referralcodes.com"]
        self.assertEqual(forum.url, "https://forum.referralcodes.com/t/free-week/5507")
        self.assertEqual(forum.ts, self.NOW)
        self.assertEqual(forum.author, "alice")
        self.assertEqual(extract_codes(forum.text), ["AbCdEf1234"])
        wappler = by_source["discourse:community.wappler.io"]
        self.assertEqual(wappler.url, "https://community.wappler.io/t/passes/65339")
        self.assertEqual(extract_codes(wappler.text), ["QwErTy9876"])
        self.assertFalse(any("/t/9.json" in url for url in calls))
        self.assertTrue(
            any(
                urllib.parse.urlparse(url).path == "/search.json"
                and urllib.parse.parse_qs(urllib.parse.urlparse(url).query).get("page") == ["2"]
                for url in calls
            )
        )

    def test_fetch_discourse_topic_limit(self):
        topic_calls = []

        def fake_get_json(url, **kwargs):
            parsed = urllib.parse.urlparse(url)
            qs = urllib.parse.parse_qs(parsed.query)
            if parsed.path == "/search.json":
                if (
                    parsed.netloc == "forum.referralcodes.com"
                    and qs.get("q") == ["claude.ai/referral"]
                    and qs.get("page") == ["1"]
                ):
                    return {"topics": [{"id": i, "title": "x"} for i in range(1, 26)]}
                return {"topics": []}
            if parsed.path == "/latest.json":
                return {"topics": []}
            if parsed.path.startswith("/t/"):
                topic_calls.append(parsed.path)
                return {
                    "title": "t",
                    "slug": "s",
                    "post_stream": {"posts": [{"cooked": "<p>https://claude.ai/referral/AbCdEf1234</p>"}]},
                }
            raise http_error(url)

        with patch.object(sources, "get_json", side_effect=fake_get_json):
            items = sources.fetch_discourse(self.NOW, {})

        self.assertEqual(len(topic_calls), sources.DISCOURSE_TOPIC_LIMIT)
        self.assertEqual(len(items), sources.DISCOURSE_TOPIC_LIMIT)

    def test_fetch_discourse_partial_and_all_failure(self):
        def partial_get_json(url, **kwargs):
            parsed = urllib.parse.urlparse(url)
            if parsed.netloc == "forum.referralcodes.com":
                raise RuntimeError("down")
            if parsed.path == "/latest.json":
                return {"topics": [{"id": 65339, "title": "Free Claude Guest Pass"}]}
            if parsed.path == "/search.json":
                return {"topics": []}
            if parsed.path == "/t/65339.json":
                return {
                    "title": "Free Claude Guest Pass",
                    "slug": "passes",
                    "post_stream": {"posts": [{"cooked": "<p>https://claude.ai/referral/QwErTy9876</p>"}]},
                }
            raise http_error(url)

        with patch.object(sources, "get_json", side_effect=partial_get_json):
            items = sources.fetch_discourse(self.NOW, {})
        self.assertEqual(len(items), 1)
        self.assertEqual(extract_codes(items[0].text), ["QwErTy9876"])

        with patch.object(sources, "get_json", side_effect=RuntimeError("down")):
            with self.assertRaises(RuntimeError):
                sources.fetch_discourse(self.NOW, {})


class StaticPagesTests(unittest.TestCase):
    NOW = 1798100520.0

    def test_fetch_static_pages_defaults_extra_and_href(self):
        calls = []

        def fake_get_text(url, **kwargs):
            calls.append((url, kwargs))
            if url == "https://tiehoy.com/invites/claude/":
                return '<html><a href="https://claude.ai/referral/AbCdEf1234">claim</a></html>'
            if url == "https://example.com/extra":
                return "<p>https://claude.ai/referral/QwErTy9876</p>"
            return "<p>nothing here</p>"

        env = {"EXTRA_STATIC_PAGES": "https://example.com/extra, https://example.com/empty"}
        with patch.object(sources, "get_text", side_effect=fake_get_text):
            items = sources.fetch_static_pages(self.NOW, env)

        urls = [url for url, _ in calls]
        for default in sources.STATIC_PAGES:
            self.assertIn(default, urls)
        self.assertIn("https://example.com/extra", urls)
        self.assertIn("https://example.com/empty", urls)
        self.assertEqual(len(calls), len(sources.STATIC_PAGES) + 2)
        self.assertEqual(calls[0][1]["timeout"], 20)
        self.assertIn("text/html", calls[0][1]["headers"]["Accept"])
        self.assertEqual([item.url for item in items], ["https://tiehoy.com/invites/claude/", "https://example.com/extra"])
        self.assertTrue(all(item.source == "static_pages" for item in items))
        self.assertTrue(all(item.ts == self.NOW for item in items))
        self.assertEqual(extract_codes(items[0].text), ["AbCdEf1234"])
        self.assertEqual(extract_codes(items[1].text), ["QwErTy9876"])

    def test_fetch_static_pages_partial_and_all_failure(self):
        def partial_get_text(url, **kwargs):
            if url == "https://tiehoy.com/invites/claude/":
                raise RuntimeError("boom")
            if url == "https://klinch.app/en/blog/claude-code-free/":
                return "<p>https://claude.ai/referral/AbCdEf1234</p>"
            return "<p>none</p>"

        with patch.object(sources, "get_text", side_effect=partial_get_text):
            items = sources.fetch_static_pages(self.NOW, {})
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].url, "https://klinch.app/en/blog/claude-code-free/")

        with patch.object(sources, "get_text", side_effect=RuntimeError("down")):
            with self.assertRaises(RuntimeError):
                sources.fetch_static_pages(self.NOW, {})


class WebzTests(unittest.TestCase):
    NOW = 1798100520.0
    ENV = {"WEBZ_API_TOKEN": "test-token-123"}

    def _post(
        self,
        title: str = "",
        text: str = "",
        url: str = "",
        author: str = "someone",
        published: str = "2026-12-29T10:56:00.000+02:00",
    ) -> dict:
        return {
            "uuid": "post-uuid",
            "title": title,
            "text": text,
            "url": url,
            "author": author,
            "published": published,
            "thread": {"site": "example.com"},
        }

    def _news_response(self) -> dict:
        return {
            "posts": [
                self._post(
                    title="Free Claude pass",
                    text="grab https://claude.ai/referral/GNnPjENPvw",
                    url="https://news.example.com/article",
                ),
                self._post(
                    title="No code here",
                    text="just chatting",
                    url="https://news.example.com/other",
                ),
            ],
            "total_results": 2,
            "balance": 4.64,
            "cost": 0.02,
        }

    def _forums_response(self) -> dict:
        return {
            "posts": [
                self._post(
                    text="pass https://claude.ai/referral/YQ9HGjX_-Q",
                    url="https://v2ex.com/t/123",
                ),
                self._post(
                    title="claude.ai/referral/h1MpujA-4g",
                    url="https://r10.net/thread/1",
                ),
            ],
            "total_results": 2,
            "balance": 4.60,
            "cost": 0.04,
        }

    def test_skip_source_when_token_missing(self):
        for env in ({}, {"WEBZ_API_TOKEN": ""}, {"WEBZ_API_TOKEN": "   "}):
            with self.assertRaises(sources.SkipSource):
                sources.fetch_webz(self.NOW, env)

    def test_fetch_webz_requests_two_endpoints_with_bearer(self):
        calls = []

        def fake_get_json(url, **kwargs):
            calls.append((url, kwargs))
            if "/api/news?" in url:
                return self._news_response()
            return self._forums_response()

        with patch.object(sources, "get_json", side_effect=fake_get_json):
            items = sources.fetch_webz(self.NOW, self.ENV)

        self.assertEqual(len(calls), 2)
        parsed = [urllib.parse.urlparse(url) for url, _kwargs in calls]
        self.assertEqual([p.path for p in parsed], ["/api/news", "/api/forums"])
        for p in parsed:
            qs = urllib.parse.parse_qs(p.query)
            self.assertEqual(qs["q"], ['"claude.ai/referral"'])
            self.assertEqual(qs["size"], ["10"])
            self.assertEqual(qs["sort"], ["published"])
            self.assertEqual(qs["order"], ["desc"])
        for _url, kwargs in calls:
            self.assertEqual(kwargs["headers"]["Authorization"], "Bearer test-token-123")
            self.assertEqual(kwargs["retries"], 0)

        self.assertEqual(
            [(item.source, item.url) for item in items],
            [
                ("webz:news", "https://news.example.com/article"),
                ("webz:forums", "https://v2ex.com/t/123"),
                ("webz:forums", "https://r10.net/thread/1"),
            ],
        )
        for item in items:
            self.assertEqual(item.ts, self.NOW)
        self.assertEqual(extract_codes(items[2].text), ["h1MpujA-4g"])

    def test_item_text_combines_title_text_and_url_and_uses_discovery_time(self):
        data = {
            "posts": [
                self._post(
                    title="Free Claude pass",
                    text="claim now",
                    url="https://claude.ai/referral/GNnPjENPvw",
                    published="2026-12-29T10:56:00.000+02:00",
                )
            ]
        }
        with patch.object(sources, "get_json", side_effect=[data, {"posts": []}]):
            items = sources.fetch_webz(self.NOW, self.ENV)
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertIn("Free Claude pass", item.text)
        self.assertIn("claim now", item.text)
        self.assertIn("https://claude.ai/referral/GNnPjENPvw", item.text)
        self.assertEqual(item.ts, self.NOW)
        self.assertEqual(item.url, "https://claude.ai/referral/GNnPjENPvw")
        self.assertEqual(extract_codes(item.text), ["GNnPjENPvw"])

    def test_posts_without_codes_produce_no_item(self):
        data = {"posts": [self._post(title="no links", text="nothing", url="https://e.com/x")]}
        with patch.object(sources, "get_json", side_effect=[data, data]):
            items = sources.fetch_webz(self.NOW, self.ENV)
        self.assertEqual(items, [])

    def test_partial_failure_keeps_other_endpoint_items(self):
        def fake_get_json(url, **kwargs):
            if "/api/news?" in url:
                raise http_error(url, 500)
            return self._forums_response()

        with patch.object(sources, "get_json", side_effect=fake_get_json):
            items = sources.fetch_webz(self.NOW, self.ENV)
        self.assertEqual([item.source for item in items], ["webz:forums", "webz:forums"])

    def test_all_endpoints_fail_raises_runtime_error_without_token(self):
        def fake_get_json(url, **kwargs):
            raise http_error(url, 500)

        with patch.object(sources, "get_json", side_effect=fake_get_json):
            with self.assertRaises(RuntimeError) as ctx:
                sources.fetch_webz(self.NOW, self.ENV)
        self.assertIn("news", str(ctx.exception))
        self.assertIn("forums", str(ctx.exception))
        self.assertNotIn("test-token-123", str(ctx.exception))

    def test_401_unauthorized_raises_runtime_error_with_status(self):
        def fake_get_json(url, **kwargs):
            raise http_error(url, 401)

        with patch.object(sources, "get_json", side_effect=fake_get_json):
            with self.assertRaises(RuntimeError) as ctx:
                sources.fetch_webz(self.NOW, self.ENV)
        self.assertIn("401", str(ctx.exception))
        self.assertNotIn("test-token-123", str(ctx.exception))

    def test_401_on_one_endpoint_still_returns_other_items(self):
        def fake_get_json(url, **kwargs):
            if "/api/news?" in url:
                raise http_error(url, 401)
            return self._forums_response()

        with patch.object(sources, "get_json", side_effect=fake_get_json):
            items = sources.fetch_webz(self.NOW, self.ENV)
        self.assertEqual(len(items), 2)

    def test_429_on_both_endpoints_raises_runtime_error_with_status(self):
        def fake_get_json(url, **kwargs):
            raise http_error(url, 429)

        with patch.object(sources, "get_json", side_effect=fake_get_json):
            with self.assertRaises(RuntimeError) as ctx:
                sources.fetch_webz(self.NOW, self.ENV)
        self.assertIn("429", str(ctx.exception))

    def test_429_on_one_endpoint_still_returns_other_items(self):
        def fake_get_json(url, **kwargs):
            if "/api/forums?" in url:
                raise http_error(url, 429)
            return self._news_response()

        with patch.object(sources, "get_json", side_effect=fake_get_json):
            items = sources.fetch_webz(self.NOW, self.ENV)
        self.assertEqual([item.source for item in items], ["webz:news"])

    def test_error_body_redacts_token(self):
        def fake_get_json(url, **kwargs):
            body = io.BytesIO(b'{"detail":"bad token test-token-123"}')
            raise urllib.error.HTTPError(url, 401, "Unauthorized", {}, body)

        with patch.object(sources, "get_json", side_effect=fake_get_json):
            with self.assertRaises(RuntimeError) as ctx:
                sources.fetch_webz(self.NOW, self.ENV)
        self.assertIn("401", str(ctx.exception))
        self.assertNotIn("test-token-123", str(ctx.exception))


class TregTests(unittest.TestCase):
    NOW = 1798100520.0
    ENV = {"TREG_API_TOKEN": "test-treg-token-123"}

    def _web_response(self) -> dict:
        return {
            "output": {
                "results": [
                    {
                        "position": 1,
                        "title": "Free Claude pass",
                        "site_name": "example.com",
                        "snippet": "grab https://claude.ai/referral/WebCode1234",
                        "url": "https://example.com/free-claude",
                    },
                    {
                        "position": 2,
                        "title": "No code here",
                        "description": "just chatting",
                        "url": "https://example.com/other",
                    },
                ],
                "count": 2,
            },
            "raw": {"results": []},
            "_treg": {"served_by": "crawl4ai.web.search", "outcome": "hit", "charged_micro": 0},
        }

    def _x_response(self) -> dict:
        return {
            "output": {
                "posts": [
                    {
                        "text": "claim https://claude.ai/referral/XCode12345",
                        "url": "https://x.com/someone/status/1",
                        "authorUsername": "someone",
                    },
                    {"text": "nothing here", "url": "https://x.com/someone/status/2"},
                ],
                "next_cursor": None,
            },
            "raw": {},
            "_treg": {"served_by": "crawl4ai.x.search.posts", "outcome": "hit"},
        }

    def _reddit_response(self) -> dict:
        return {
            "output": {
                "posts": [
                    {
                        "title": "claude pass",
                        "selftext": "https://claude.ai/referral/RedditCode1",
                        "url": "https://www.reddit.com/r/test/comments/1",
                        "author": "redditor",
                    },
                    {
                        "title": "no code",
                        "selftext": "chat",
                        "url": "https://www.reddit.com/r/test/comments/2",
                    },
                ]
            },
            "raw": {},
            "_treg": {"served_by": "crawl4ai.reddit.search.posts", "outcome": "hit"},
        }

    def _threads_response(self) -> dict:
        return {
            "success": True,
            "credits_charged": 1,
            "posts": [
                {
                    "id": "1",
                    "code": "ABC123",
                    "caption": {"text": "get https://claude.ai/referral/ThreadsCode1"},
                    "like_count": 5,
                    "taken_at": 1798000000,
                    "user": {"username": "threadster", "full_name": "Thread User"},
                },
                {
                    "id": "2",
                    "code": "DEF456",
                    "caption": {"text": "no links"},
                    "user": {"username": "other"},
                },
            ],
        }

    def _all_responses(self):
        return [self._web_response(), self._x_response(), self._reddit_response(), self._threads_response()]

    def test_skip_source_when_token_missing(self):
        for env in ({}, {"TREG_API_TOKEN": ""}, {"TREG_API_TOKEN": "   "}):
            with self.assertRaises(sources.SkipSource):
                sources.fetch_treg(self.NOW, env)

    def test_fetch_treg_requests_four_endpoints_with_auth_and_query(self):
        calls = []

        def fake_get_json(url, **kwargs):
            calls.append((url, kwargs))
            return self._all_responses()[len(calls) - 1]

        with patch.object(sources, "get_json", side_effect=fake_get_json):
            items = sources.fetch_treg(self.NOW, self.ENV)

        self.assertEqual(len(calls), 4)
        expected_tools = [
            "treg.web.search:free",
            "treg.x.search.posts:free",
            "treg.reddit.search.posts:free",
            "scrapecreators.v1-threads-search:free",
        ]
        for (url, kwargs), tool_id in zip(calls, expected_tools):
            parsed = urllib.parse.urlparse(url)
            self.assertEqual(f"{parsed.scheme}://{parsed.netloc}{parsed.path}", f"https://treg.to/call/{tool_id}")
            self.assertEqual(kwargs["headers"]["X-Treg-Token"], "test-treg-token-123")
            self.assertEqual(kwargs["retries"], 0)
        for _url, kwargs in calls[:3]:
            self.assertEqual(kwargs["method"], "POST")
            self.assertEqual(json.loads(kwargs["data"]), {"q": '"claude.ai/referral"'})
            self.assertEqual(kwargs["headers"]["Content-Type"], "application/json")
        threads_url, threads_kwargs = calls[3]
        self.assertEqual(urllib.parse.parse_qs(urllib.parse.urlparse(threads_url).query), {"query": ['"claude.ai/referral"']})
        self.assertEqual(threads_kwargs.get("method", "GET"), "GET")
        self.assertNotIn("data", threads_kwargs)

        self.assertEqual(
            [item.source for item in items],
            ["treg:web", "treg:x", "treg:reddit", "treg:threads"],
        )
        self.assertEqual(
            [item.url for item in items],
            [
                "https://example.com/free-claude",
                "https://x.com/someone/status/1",
                "https://www.reddit.com/r/test/comments/1",
                "https://www.threads.net/@threadster/post/ABC123",
            ],
        )
        for item in items:
            self.assertEqual(item.ts, self.NOW)
        self.assertEqual(
            [extract_codes(item.text) for item in items],
            [["WebCode1234"], ["XCode12345"], ["RedditCode1"], ["ThreadsCode1"]],
        )

    def test_item_text_combines_title_snippet_and_url_and_uses_discovery_time(self):
        data = {
            "output": {
                "results": [
                    {
                        "title": "Free Claude pass",
                        "description": "claim now",
                        "url": "https://claude.ai/referral/GNnPjENPvw",
                    }
                ]
            },
            "_treg": {"outcome": "hit"},
        }
        with patch.object(sources, "get_json", side_effect=[data, {"posts": []}, {"posts": []}, {"posts": []}]):
            items = sources.fetch_treg(self.NOW, self.ENV)
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item.source, "treg:web")
        self.assertIn("Free Claude pass", item.text)
        self.assertIn("claim now", item.text)
        self.assertIn("https://claude.ai/referral/GNnPjENPvw", item.text)
        self.assertEqual(item.ts, self.NOW)
        self.assertEqual(item.url, "https://claude.ai/referral/GNnPjENPvw")
        self.assertEqual(extract_codes(item.text), ["GNnPjENPvw"])

    def test_result_without_codes_produces_no_item(self):
        empty = {
            "output": {
                "results": [{"title": "no links", "snippet": "nothing", "url": "https://e.com/x"}],
                "posts": [{"text": "no links", "url": "https://x.com/a/status/1"}],
            }
        }
        with patch.object(sources, "get_json", side_effect=[empty, empty, empty, {"posts": []}]):
            items = sources.fetch_treg(self.NOW, self.ENV)
        self.assertEqual(items, [])

    def test_direct_provider_shapes_and_nested_field_fallbacks(self):
        web = {
            "results": [
                {
                    "name": "Direct result",
                    "description": "see https://claude.ai/referral/AltCode1234",
                    "link": "https://site.example/direct",
                }
            ],
            "count": 1,
        }
        x = {
            "output": {
                "posts": [
                    {
                        "text": "shortened https://t.co/abc",
                        "entities": {
                            "urls": [{"expanded_url": "https://claude.ai/referral/XEntity1234"}]
                        },
                        "author": {"username": "entity_user"},
                    }
                ]
            }
        }
        reddit = {"posts": [{"title": "claude.ai/referral/RedditAlt1", "url": "https://reddit.com/r/a/comments/1"}]}
        threads = {"posts": [{"text": "https://claude.ai/referral/ThreadAlt1", "url": "https://threads.net/x"}]}
        with patch.object(sources, "get_json", side_effect=[web, x, reddit, threads]):
            items = sources.fetch_treg(self.NOW, self.ENV)
        self.assertEqual(
            [extract_codes(item.text) for item in items],
            [["AltCode1234"], ["XEntity1234"], ["RedditAlt1"], ["ThreadAlt1"]],
        )
        self.assertEqual(items[0].url, "https://site.example/direct")
        self.assertEqual(items[1].url, "")
        self.assertEqual(items[1].author, "entity_user")

    def test_partial_failure_keeps_other_endpoint_items(self):
        def fake_get_json(url, **kwargs):
            if "treg.web.search:free" in url:
                raise http_error(url, 500)
            if "treg.x.search.posts:free" in url:
                return self._x_response()
            if "treg.reddit.search.posts:free" in url:
                body = io.BytesIO(
                    b'{"detail":{"error":"sponsored_refused","message":"Used up for today."}}'
                )
                raise urllib.error.HTTPError(url, 429, "Too Many Requests", {"Retry-After": "3600"}, body)
            return self._threads_response()

        with patch.object(sources, "get_json", side_effect=fake_get_json):
            items = sources.fetch_treg(self.NOW, self.ENV)
        self.assertEqual([item.source for item in items], ["treg:x", "treg:threads"])

    def test_all_endpoints_fail_raises_runtime_error_without_token(self):
        def fake_get_json(url, **kwargs):
            raise http_error(url, 500)

        with patch.object(sources, "get_json", side_effect=fake_get_json):
            with self.assertRaises(RuntimeError) as ctx:
                sources.fetch_treg(self.NOW, self.ENV)
        self.assertIn("500", str(ctx.exception))
        self.assertIn("treg:web", str(ctx.exception))
        self.assertIn("treg:x", str(ctx.exception))
        self.assertNotIn("test-treg-token-123", str(ctx.exception))

    def test_401_unauthorized_raises_runtime_error_with_status(self):
        def fake_get_json(url, **kwargs):
            raise http_error(url, 401)

        with patch.object(sources, "get_json", side_effect=fake_get_json):
            with self.assertRaises(RuntimeError) as ctx:
                sources.fetch_treg(self.NOW, self.ENV)
        self.assertIn("401", str(ctx.exception))
        self.assertNotIn("test-treg-token-123", str(ctx.exception))

    def test_429_limit_refusal_on_all_endpoints_raises_runtime_error(self):
        def fake_get_json(url, **kwargs):
            body = io.BytesIO(
                b'{"detail":{"error":"sponsored_refused","endpoint_id":"treg.web.search:free",'
                b'"message":"Used up for today. They reset at 00:00 UTC."}}'
            )
            raise urllib.error.HTTPError(url, 429, "Too Many Requests", {"Retry-After": "3600"}, body)

        with patch.object(sources, "get_json", side_effect=fake_get_json):
            with self.assertRaises(RuntimeError) as ctx:
                sources.fetch_treg(self.NOW, self.ENV)
        message = str(ctx.exception)
        self.assertIn("429", message)
        self.assertIn("sponsored_refused", message)
        self.assertIn("Used up for today", message)
        self.assertIn("retry-after 3600", message)
        self.assertNotIn("test-treg-token-123", message)

    def test_429_on_one_endpoint_still_returns_other_items(self):
        def fake_get_json(url, **kwargs):
            if "treg.x.search.posts:free" in url:
                body = io.BytesIO(b'{"detail":{"error":"sponsored_refused","message":"limit reached"}}')
                raise urllib.error.HTTPError(url, 429, "Too Many Requests", {}, body)
            if "treg.web.search:free" in url:
                return self._web_response()
            if "treg.reddit.search.posts:free" in url:
                return self._reddit_response()
            return self._threads_response()

        with patch.object(sources, "get_json", side_effect=fake_get_json):
            items = sources.fetch_treg(self.NOW, self.ENV)
        self.assertEqual(
            [item.source for item in items], ["treg:web", "treg:reddit", "treg:threads"]
        )

    def test_routed_limit_miss_body_is_reported_as_error(self):
        limit_miss = {
            "output": {"results": [], "posts": []},
            "raw": None,
            "_treg": {
                "outcome": "miss",
                "message": "The free providers asked had no answer, and a limit on free calls kept the rest from being asked. Used up for today.",
            },
        }
        with patch.object(sources, "get_json", side_effect=[limit_miss] * 4):
            with self.assertRaises(RuntimeError) as ctx:
                sources.fetch_treg(self.NOW, self.ENV)
        self.assertIn("limit on free calls", str(ctx.exception))

    def test_routed_limit_miss_on_one_endpoint_keeps_other_items(self):
        limit_miss = {
            "output": {"results": []},
            "raw": None,
            "_treg": {"outcome": "miss", "message": "limit on free calls kept the rest from being asked"},
        }
        with patch.object(
            sources, "get_json", side_effect=[limit_miss, self._x_response(), {"posts": []}, {"posts": []}]
        ):
            items = sources.fetch_treg(self.NOW, self.ENV)
        self.assertEqual([item.source for item in items], ["treg:x"])

    def test_empty_miss_without_limit_message_returns_no_items(self):
        empty_miss = {"output": {"results": [], "posts": []}, "raw": None, "_treg": {"outcome": "miss"}}
        with patch.object(sources, "get_json", side_effect=[empty_miss] * 4):
            items = sources.fetch_treg(self.NOW, self.ENV)
        self.assertEqual(items, [])

    def test_unknown_json_handled_gracefully(self):
        with patch.object(sources, "get_json", side_effect=[{"unexpected": True}, "text", None, []]):
            items = sources.fetch_treg(self.NOW, self.ENV)
        self.assertEqual(items, [])

    def test_error_body_redacts_token(self):
        def fake_get_json(url, **kwargs):
            body = io.BytesIO(b'{"detail":"bad token test-treg-token-123"}')
            raise urllib.error.HTTPError(url, 401, "Unauthorized", {}, body)

        with patch.object(sources, "get_json", side_effect=fake_get_json):
            with self.assertRaises(RuntimeError) as ctx:
                sources.fetch_treg(self.NOW, self.ENV)
        self.assertIn("401", str(ctx.exception))
        self.assertNotIn("test-treg-token-123", str(ctx.exception))


class ParrainageTests(unittest.TestCase):
    NOW = 1798100520.0
    PAGE = """<html><body>
      <p>Lien de parrainage : https://claude.ai/referral/ZCG1B-1ofA</p>
      <p>Autre lien: <a href="https://claude.ai/referral/Fh0f3DWMAA?s=claude_ai">claim</a></p>
      <button class="offer-ref-copy" data-copy="O-dtCtf4ow" data-copy-type="code"><span class="offer-ref-value">O-dtCtf4ow</span> copy</button>
      <button class="offer-ref-copy" data-copy-type="lien" data-copy="https&#x3A;&#x2F;&#x2F;claude.ai&#x2F;referral&#x2F;0pnSyFsSrg">copy</button>
      <button class="offer-ref-copy" data-copy="QRR1DS" data-copy-type="code">copy</button>
      <p>Ancien code QRR1DS sans lien.</p>
    </body></html>"""

    def test_parse_page_extracts_url_and_data_copy_codes(self):
        items = sources.parse_parrainage_page(self.PAGE, self.NOW)
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item.source, "parrainage")
        self.assertEqual(item.ts, self.NOW)
        self.assertEqual(item.url, sources.PARRAINAGE_URL)
        self.assertTrue(item.strict)
        self.assertEqual(
            sorted(extract_codes(item.text, strict=True)),
            ["0pnSyFsSrg", "Fh0f3DWMAA", "O-dtCtf4ow", "ZCG1B-1ofA"],
        )

    def test_parse_page_without_codes_returns_no_items(self):
        page = (
            "<html><body><p>Code de parrainage QRR1DS</p>"
            '<button data-copy="QRR1DS" data-copy-type="code">copy</button>'
            '<button data-copy="https://example.com/not-claude" data-copy-type="lien">copy</button>'
            "</body></html>"
        )
        self.assertEqual(sources.parse_parrainage_page(page, self.NOW), [])

    def test_fetch_parrainage_requests_browser_headers(self):
        calls = []

        def fake_get_text(url, **kwargs):
            calls.append((url, kwargs))
            return self.PAGE

        with patch.object(sources, "get_text", side_effect=fake_get_text):
            items = sources.fetch_parrainage(self.NOW, {})

        self.assertEqual(len(calls), 1)
        url, kwargs = calls[0]
        self.assertEqual(url, "https://parrainage.co/site/claude")
        self.assertEqual(kwargs["timeout"], 25)
        self.assertIn("Mozilla/5.0", kwargs["headers"]["User-Agent"])
        self.assertIn("text/html", kwargs["headers"]["Accept"])
        self.assertEqual(len(items), 1)


class WeirTests(unittest.TestCase):
    NOW = 1798100520.0
    ENV = {"WEIR_API_KEY": "weir-test-key"}
    RESETS = "2026-12-26T08:22:00Z"
    RESETS_1D = "2026-12-25T08:22:00Z"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state_path = os.path.join(self._tmp.name, "state", "weir_budget.json")
        patcher = patch.object(sources, "WEIR_STATE_PATH", self.state_path)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.calls = []
        self.usage_remaining = 1856
        self.usage_resets = self.RESETS
        self.x_responses = []
        self.reddit_responses = []

    def _state(self):
        with open(self.state_path, "r", encoding="utf-8") as fh:
            return json.load(fh)

    def _write_state(self, data):
        os.makedirs(os.path.dirname(self.state_path), exist_ok=True)
        with open(self.state_path, "w", encoding="utf-8") as fh:
            json.dump(data, fh)

    def _http(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if url == sources.WEIR_USAGE_URL:
            body = {
                "data": {
                    "freeGrant": {
                        "granted": 2000,
                        "remaining": self.usage_remaining,
                        "resetsAt": self.usage_resets,
                        "tier": "free",
                    }
                }
            }
            return json.dumps(body).encode()
        if url == sources.WEIR_X_URL:
            if not self.x_responses:
                return json.dumps({"data": [], "meta": {}}).encode()
            item = self.x_responses.pop(0)
            if isinstance(item, Exception):
                raise item
            body, headers = item if isinstance(item, tuple) else (item, {})
            headers_out = kwargs.get("headers_out")
            if headers_out is not None:
                headers_out.update(headers)
            return json.dumps(body).encode()
        if url == sources.WEIR_REDDIT_URL:
            if not self.reddit_responses:
                return json.dumps({"data": []}).encode()
            item = self.reddit_responses.pop(0)
            if isinstance(item, Exception):
                raise item
            body, headers = item if isinstance(item, tuple) else (item, {})
            headers_out = kwargs.get("headers_out")
            if headers_out is not None:
                headers_out.update(headers)
            return json.dumps(body).encode()
        raise AssertionError(url)

    def _fetch(self, now=None, env=None):
        now = self.NOW if now is None else now
        with patch.object(sources, "http_get", side_effect=self._http):
            return sources.fetch_weir(now, self.ENV if env is None else env)

    def _x_error(self, code, headers=None):
        return urllib.error.HTTPError(
            sources.WEIR_X_URL, code, "err", headers or {}, io.BytesIO(b"{}")
        )

    def _reddit_error(self, code, headers=None):
        return urllib.error.HTTPError(
            sources.WEIR_REDDIT_URL, code, "err", headers or {}, io.BytesIO(b"{}")
        )

    @staticmethod
    def _x_post(code="AbCdEf1234"):
        return {
            "text": f"Free Claude guest pass https://claude.ai/referral/{code}",
            "url": "https://x.com/user/status/1",
            "createdAt": "2026-12-24T08:20:00Z",
            "authorHandle": "user",
            "entities": {"urls": []},
        }

    @staticmethod
    def _reddit_post(code="E8rPB6nmxA"):
        return {
            "title": "pass",
            "selftext": f"https://claude.ai/referral/{code}",
            "permalink": "/r/test/comments/1",
            "createdAt": "2026-12-24T08:00:00Z",
        }

    def test_skip_source_when_key_missing(self):
        for env in ({}, {"WEIR_API_KEY": ""}, {"WEIR_API_KEY": "   "}):
            with self.assertRaises(sources.SkipSource):
                sources.fetch_weir(self.NOW, env)
        self.assertEqual(self.calls, [])

    def test_first_run_fetches_usage_x_and_reddit_with_budget(self):
        self.x_responses = [
            ({"data": [self._x_post("AbCdEf1234"), self._x_post("QwErTy9876")], "meta": {}}, {"x-credits-charged": "3"})
        ]
        self.reddit_responses = [
            ({"data": [self._reddit_post("E8rPB6nmxA")]}, {"x-credits-charged": "4"})
        ]
        items = self._fetch()

        self.assertEqual(
            [url for url, _ in self.calls],
            [sources.WEIR_USAGE_URL, sources.WEIR_X_URL, sources.WEIR_REDDIT_URL],
        )
        self.assertEqual(self.calls[0][1]["method"], "GET")
        for _url, kwargs in self.calls:
            self.assertEqual(kwargs["headers"]["Authorization"], "Bearer weir-test-key")
            self.assertEqual(kwargs["retries"], 0)
        x_body = json.loads(self.calls[1][1]["data"])
        self.assertEqual(x_body["query"], "url:claude.ai/referral -filter:nativeretweets")
        self.assertEqual(x_body["since"], "2026-12-24T07:22:00Z")
        self.assertEqual(x_body["until"], "2026-12-24T08:22:00Z")
        self.assertEqual(x_body["sort"], "latest")
        self.assertEqual(x_body["limit"], 20)
        self.assertNotIn("cursor", x_body)
        reddit_body = json.loads(self.calls[2][1]["data"])
        self.assertEqual(reddit_body["sort"], "new")
        self.assertEqual(reddit_body["time"], "hour")
        self.assertEqual(reddit_body["limit"], 20)

        self.assertEqual([item.source for item in items], ["weir:x", "weir:x", "weir:reddit"])
        self.assertEqual(extract_codes(items[0].text), ["AbCdEf1234"])
        self.assertEqual(extract_codes(items[2].text), ["E8rPB6nmxA"])
        state = self._state()
        self.assertEqual(state["day"], "2026-12-24")
        self.assertEqual(state["spent"], 7)
        self.assertEqual(state["free_remaining"], 1849)
        self.assertEqual(state["daily_limit"], 928)
        self.assertEqual(state["last_x_search"], self.NOW)
        self.assertEqual(state["last_reddit_search"], self.NOW)
        self.assertEqual(state["x_checkpoint"], {"completed_at": "2026-12-24T08:22:00Z"})
        self.assertNotIn("cooldown_until", state)
        self.assertFalse(os.path.exists(self.state_path + ".tmp"))

    def test_missing_charge_header_uses_estimated_cost(self):
        self._write_state({"last_reddit_search": self.NOW})
        self.x_responses = [{"data": [self._x_post("AbCdEf1234"), self._x_post("QwErTy9876")], "meta": {}}]
        items = self._fetch()
        self.assertEqual(len(items), 2)
        state = self._state()
        self.assertEqual(state["spent"], 3)
        self.assertEqual(state["free_remaining"], 1853)

    def test_remaining_below_max_charge_skips_before_search(self):
        self._write_state({"last_reddit_search": self.NOW})
        self.usage_remaining = 20
        self.usage_resets = self.RESETS_1D
        self.x_responses = [{"data": [self._x_post()], "meta": {}}]
        items = self._fetch()
        self.assertEqual(items, [])
        self.assertEqual([url for url, _ in self.calls], [sources.WEIR_USAGE_URL])
        self.assertEqual(self._state()["free_remaining"], 20)

    def test_reddit_requires_61_credit_headroom(self):
        self._write_state({"last_x_search": self.NOW, "last_reddit_search": 0})
        self.usage_remaining = 60
        self.usage_resets = self.RESETS_1D
        self.reddit_responses = [{"data": [self._reddit_post()]}]
        self.assertEqual(self._fetch(), [])
        self.assertEqual([url for url, _ in self.calls], [sources.WEIR_USAGE_URL])

        self.calls = []
        self._write_state({"last_x_search": self.NOW, "last_reddit_search": 0})
        self.usage_remaining = 61
        items = self._fetch()
        self.assertEqual([url for url, _ in self.calls], [sources.WEIR_USAGE_URL, sources.WEIR_REDDIT_URL])
        self.assertEqual(len(items), 1)
        state = self._state()
        self.assertEqual(state["spent"], 4)
        self.assertEqual(state["free_remaining"], 57)
        self.assertEqual(state["last_reddit_search"], self.NOW)

    def test_daily_budget_pause_and_new_day_reset(self):
        self._write_state({"day": "2026-12-24", "spent": 50, "last_reddit_search": self.NOW})
        self.usage_remaining = 85
        self.usage_resets = self.RESETS
        self.x_responses = [{"data": [], "meta": {}}]
        self.assertEqual(self._fetch(), [])
        self.assertEqual([url for url, _ in self.calls], [sources.WEIR_USAGE_URL])
        state = self._state()
        self.assertEqual(state["daily_limit"], 67)
        self.assertEqual(state["spent"], 50)

        self.calls = []
        self._write_state({"day": "2026-12-23", "spent": 50, "last_reddit_search": self.NOW})
        self.x_responses = [({"data": [], "meta": {}}, {"x-credits-charged": "1"})]
        self._fetch()
        self.assertEqual([url for url, _ in self.calls], [sources.WEIR_USAGE_URL, sources.WEIR_X_URL])
        state = self._state()
        self.assertEqual(state["day"], "2026-12-24")
        self.assertEqual(state["spent"], 1)
        self.assertEqual(state["daily_limit"], 42)

    def test_x_search_cadence_is_30_minutes(self):
        self._write_state({"last_reddit_search": self.NOW})
        self._fetch(self.NOW)
        self.assertEqual(len(self.calls), 2)
        self._fetch(self.NOW + 1799)
        self.assertEqual(len(self.calls), 2)
        self._fetch(self.NOW + 1800)
        self.assertEqual(len(self.calls), 4)
        self.assertEqual(self._state()["last_x_search"], self.NOW + 1800)

    def test_reddit_search_cadence_is_daily(self):
        self._write_state({"last_x_search": self.NOW, "last_reddit_search": 0})
        self._fetch(self.NOW + 10)
        self.assertEqual([url for url, _ in self.calls], [sources.WEIR_USAGE_URL, sources.WEIR_REDDIT_URL])
        self._fetch(self.NOW + 20)
        self.assertEqual(len(self.calls), 2)
        self._fetch(self.NOW + 1810)
        self.assertEqual(
            [url for url, _ in self.calls],
            [sources.WEIR_USAGE_URL, sources.WEIR_REDDIT_URL, sources.WEIR_USAGE_URL, sources.WEIR_X_URL],
        )

    def test_x_search_follows_cursor_and_checkpoints(self):
        self._write_state({"last_reddit_search": self.NOW})
        self.x_responses = [
            ({"data": [self._x_post("AbCdEf1234")], "meta": {"nextCursor": "cursor-1"}}, {"x-credits-charged": "2"}),
            ({"data": [self._x_post("QwErTy9876")], "meta": {}}, {"x-credits-charged": "2"}),
        ]
        items = self._fetch()
        x_calls = [kwargs for url, kwargs in self.calls if url == sources.WEIR_X_URL]
        self.assertEqual(len(x_calls), 2)
        first_body = json.loads(x_calls[0]["data"])
        second_body = json.loads(x_calls[1]["data"])
        self.assertNotIn("cursor", first_body)
        self.assertEqual(second_body["cursor"], "cursor-1")
        self.assertEqual(first_body["since"], second_body["since"])
        self.assertEqual(first_body["until"], second_body["until"])
        self.assertEqual([extract_codes(item.text) for item in items], [["AbCdEf1234"], ["QwErTy9876"]])
        state = self._state()
        self.assertEqual(state["spent"], 4)
        self.assertEqual(state["x_checkpoint"], {"completed_at": "2026-12-24T08:22:00Z"})

    def test_cursor_checkpoint_resumes_after_budget_stops_pages(self):
        self._write_state({"last_reddit_search": self.NOW})
        self.usage_remaining = 30
        self.usage_resets = self.RESETS_1D
        self.x_responses = [
            ({"data": [self._x_post("AbCdEf1234")], "meta": {"nextCursor": "cursor-1"}}, {"x-credits-charged": "10"})
        ]
        items = self._fetch()
        self.assertEqual(len(items), 1)
        x_calls = [kwargs for url, kwargs in self.calls if url == sources.WEIR_X_URL]
        self.assertEqual(len(x_calls), 1)
        state = self._state()
        self.assertEqual(state["free_remaining"], 20)
        self.assertEqual(
            state["x_checkpoint"],
            {
                "since": "2026-12-24T07:22:00Z",
                "until": "2026-12-24T08:22:00Z",
                "cursor": "cursor-1",
            },
        )

        self.calls = []
        self.usage_remaining = 100
        self.usage_resets = self.RESETS
        self.x_responses = [({"data": [self._x_post("QwErTy9876")], "meta": {}}, {"x-credits-charged": "2"})]
        items = self._fetch(self.NOW + 1800)
        self.assertEqual(len(items), 1)
        x_calls = [kwargs for url, kwargs in self.calls if url == sources.WEIR_X_URL]
        self.assertEqual(len(x_calls), 1)
        body = json.loads(x_calls[0]["data"])
        self.assertEqual(body["cursor"], "cursor-1")
        self.assertEqual(body["since"], "2026-12-24T07:22:00Z")
        self.assertEqual(body["until"], "2026-12-24T08:22:00Z")

    def test_x_search_window_overlaps_ten_minutes_after_completion(self):
        self._write_state(
            {
                "last_reddit_search": self.NOW,
                "x_checkpoint": {"completed_at": "2026-12-24T08:22:00Z"},
            }
        )
        self._fetch(self.NOW + 1800)
        x_calls = [kwargs for url, kwargs in self.calls if url == sources.WEIR_X_URL]
        body = json.loads(x_calls[0]["data"])
        self.assertEqual(body["since"], "2026-12-24T08:12:00Z")
        self.assertEqual(body["until"], "2026-12-24T08:52:00Z")

    def test_429_trusts_retry_after_seconds(self):
        self._write_state({"last_reddit_search": self.NOW})
        self.x_responses = [self._x_error(429, {"Retry-After": "10"})]
        with self.assertRaises(urllib.error.HTTPError):
            self._fetch(self.NOW)
        state = self._state()
        self.assertEqual(state["cooldown_until"], self.NOW + 10)
        self.assertNotIn("last_x_search", state)

        self.assertEqual(self._fetch(self.NOW + 5), [])
        self.assertEqual(len(self.calls), 2)
        self.x_responses = [({"data": [], "meta": {}}, {"x-credits-charged": "1"})]
        self._fetch(self.NOW + 11)
        self.assertEqual(len(self.calls), 4)
        self.assertEqual(self._state()["last_x_search"], self.NOW + 11)

    def test_429_trusts_retry_after_http_date(self):
        self._write_state({"last_reddit_search": self.NOW})
        self.x_responses = [self._x_error(429, {"Retry-After": formatdate(self.NOW + 120, usegmt=True)})]
        with self.assertRaises(urllib.error.HTTPError):
            self._fetch(self.NOW)
        self.assertEqual(self._state()["cooldown_until"], self.NOW + 120)
        self._fetch(self.NOW + 60)
        self.assertEqual(len(self.calls), 2)

    def test_402_pauses_until_reset_or_24_hours(self):
        self._write_state({"last_reddit_search": self.NOW})
        self.x_responses = [self._x_error(402)]
        with self.assertRaises(urllib.error.HTTPError):
            self._fetch(self.NOW)
        self.assertEqual(self._state()["cooldown_until"], self.NOW + 2 * 86400)
        self._fetch(self.NOW + 3600)
        self.assertEqual(len(self.calls), 2)

        self.calls = []
        self.usage_resets = None
        self._write_state({"last_reddit_search": self.NOW})
        self.x_responses = [self._x_error(402)]
        with self.assertRaises(urllib.error.HTTPError):
            self._fetch(self.NOW)
        self.assertEqual(self._state()["cooldown_until"], self.NOW + 24 * 3600)

    def test_403_cools_down_six_hours(self):
        self._write_state({"last_reddit_search": self.NOW})
        self.x_responses = [self._x_error(403)]
        with self.assertRaises(urllib.error.HTTPError):
            self._fetch(self.NOW)
        self.assertEqual(self._state()["cooldown_until"], self.NOW + 6 * 3600)
        self._fetch(self.NOW + 6 * 3600 - 1)
        self.assertEqual(len(self.calls), 2)
        self.x_responses = [({"data": [], "meta": {}}, {"x-credits-charged": "1"})]
        self._fetch(self.NOW + 6 * 3600)
        self.assertEqual(len(self.calls), 4)

    def test_reddit_failure_keeps_x_results_and_does_not_block_x(self):
        self.x_responses = [
            ({"data": [self._x_post("AbCdEf1234")], "meta": {}}, {"x-credits-charged": "2"})
        ]
        self.reddit_responses = [self._reddit_error(403)]
        items = self._fetch()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].source, "weir:x")
        state = self._state()
        self.assertEqual(state["last_x_search"], self.NOW)
        self.assertNotIn("last_reddit_search", state)
        self.assertEqual(state["reddit_cooldown_until"], self.NOW + 6 * 3600)
        self.assertNotIn("cooldown_until", state)

        self.calls = []
        self.x_responses = [({"data": [], "meta": {}}, {"x-credits-charged": "1"})]
        self._fetch(self.NOW + 1800)
        self.assertEqual(
            [url for url, _ in self.calls],
            [sources.WEIR_USAGE_URL, sources.WEIR_X_URL],
        )

    def test_reddit_refusing_reason_pauses_reddit_24_hours(self):
        self._write_state({"last_x_search": self.NOW, "last_reddit_search": 0})
        body = json.dumps({"error": {"details": {"reason": "reddit_refusing"}}}).encode()
        self.reddit_responses = [
            urllib.error.HTTPError(
                sources.WEIR_REDDIT_URL, 403, "err", {}, io.BytesIO(body)
            )
        ]
        with self.assertRaises(urllib.error.HTTPError):
            self._fetch()
        state = self._state()
        self.assertEqual(state["reddit_cooldown_until"], self.NOW + 24 * 3600)
        self._fetch(self.NOW + 6 * 3600)
        urls = [url for url, _ in self.calls]
        self.assertEqual(urls.count(sources.WEIR_REDDIT_URL), 1)
        self.assertEqual(urls[-2:], [sources.WEIR_USAGE_URL, sources.WEIR_X_URL])

    def test_x_second_page_failure_keeps_first_page(self):
        self._write_state({"last_reddit_search": self.NOW})
        self.x_responses = [
            ({"data": [self._x_post("AbCdEf1234")], "meta": {"nextCursor": "cursor-1"}}, {"x-credits-charged": "2"}),
            self._x_error(429, {"Retry-After": "10"}),
        ]
        items = self._fetch()
        self.assertEqual(len(items), 1)
        state = self._state()
        self.assertEqual(state["last_x_search"], self.NOW)
        self.assertEqual(state["x_checkpoint"]["cursor"], "cursor-1")
        self.assertEqual(state["cooldown_until"], self.NOW + 10)


class RegistryTests(unittest.TestCase):
    def test_new_sources_registered(self):
        names = {name for name, _fn, _override in sources.SOURCES}
        self.assertTrue(
            {
                "telegram_embed",
                "bing",
                "youtube",
                "exa",
                "github_code",
                "discourse",
                "static_pages",
                "parrainage",
                "webz",
                "treg",
            }
            <= names
        )
        self.assertIn(("exa", sources.fetch_exa, None), sources.SOURCES)
        self.assertIn(("webz", sources.fetch_webz, None), sources.SOURCES)
        self.assertIn(("treg", sources.fetch_treg, None), sources.SOURCES)
        self.assertIn(("github_code", sources.fetch_github_code, None), sources.SOURCES)
        self.assertIn(("discourse", sources.fetch_discourse, None), sources.SOURCES)
        self.assertIn(("static_pages", sources.fetch_static_pages, None), sources.SOURCES)
        self.assertIn(("parrainage", sources.fetch_parrainage, None), sources.SOURCES)

    def test_new_harvest_sources_are_slow(self):
        self.assertTrue(
            {"github_code", "discourse", "static_pages", "parrainage", "treg"}
            <= run_loop.SLOW_SOURCES
        )


if __name__ == "__main__":
    unittest.main()
