"""Offline unit tests for the extra sources (telegram_embed, bing, youtube)."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
import urllib.error
import urllib.parse
from unittest.mock import patch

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

        self.assertEqual(len(calls), 7)
        queries = []
        for url, kwargs in calls:
            parsed = urllib.parse.urlparse(url)
            self.assertEqual(parsed.netloc, "www.bing.com")
            self.assertEqual(parsed.path, "/search")
            params = urllib.parse.parse_qs(parsed.query)
            self.assertEqual(params["format"], ["rss"])
            self.assertEqual(params["count"], ["50"])
            queries.append(params["q"][0])
            self.assertEqual(kwargs["headers"]["Accept"], "application/rss+xml")
        self.assertEqual(queries[0], '"claude.ai/referral"')
        for site in ("instagram.com", "x.com", "twitter.com", "threads.net", "tiktok.com", "facebook.com"):
            self.assertIn(f'"claude.ai/referral" site:{site}', queries)
        self.assertEqual(len(items), 14)
        self.assertTrue(all(item.source == "bing" for item in items))

    def test_fetch_bing_partial_failure_keeps_items(self):
        def fake_get_text(url, **kwargs):
            if "instagram" in url:
                raise RuntimeError("boom")
            return self.RSS

        with patch.object(sources, "get_text", side_effect=fake_get_text):
            items = sources.fetch_bing(self.NOW, {})
        self.assertEqual(len(items), 12)

    def test_fetch_bing_all_fail_raises(self):
        with patch.object(sources, "get_text", side_effect=RuntimeError("down")):
            with self.assertRaises(RuntimeError):
                sources.fetch_bing(self.NOW, {})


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
        self.assertEqual(
            extract_codes(items[2].text),
            ["h1MpujA-4g"],
        )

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
        self.assertEqual(
            item.text,
            "Free Claude pass\nclaim now\nhttps://claude.ai/referral/GNnPjENPvw",
        )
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


class RegistryTests(unittest.TestCase):
    def test_new_sources_registered(self):
        names = {name for name, _fn, _override in sources.SOURCES}
        self.assertTrue({"telegram_embed", "bing", "youtube", "exa", "webz"} <= names)
        self.assertIn(("exa", sources.fetch_exa, None), sources.SOURCES)
        self.assertIn(("webz", sources.fetch_webz, None), sources.SOURCES)


if __name__ == "__main__":
    unittest.main()
