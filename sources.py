"""Public (and optional credentialed) sources that can mention Claude referral links."""

from __future__ import annotations

import base64
import gzip
import html
import json
import logging
import math
import os
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Mapping

from extract import Item, clean_text, extract_codes, is_plausible_code

logger = logging.getLogger(__name__)

USER_AGENT = "Mozilla/5.0 (compatible; ClaudePassRadar/1.0; +https://github.com/taintedsilk/claude-pass-radar)"


class SkipSource(Exception):
    """Optional source whose credentials/configuration are absent."""


# --------------------------------------------------------------------------- #
# HTTP + parsing helpers
# --------------------------------------------------------------------------- #

def http_get(
    url: str,
    *,
    timeout: float = 20,
    headers: Mapping[str, str] | None = None,
    retries: int = 1,
    method: str = "GET",
    data: bytes | None = None,
    headers_out: dict[str, str] | None = None,
) -> bytes:
    hdrs = {"User-Agent": USER_AGENT, "Accept": "*/*"}
    if headers:
        hdrs.update(headers)
    last: Exception | None = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read()
                if headers_out is not None:
                    headers_out.clear()
                    headers_out.update(
                        {str(k).lower(): str(v) for k, v in resp.headers.items()}
                    )
                if body[:2] == b"\x1f\x8b":
                    body = gzip.decompress(body)
                return body
        except urllib.error.HTTPError as exc:
            last = exc
            if exc.code in (429, 500, 502, 503, 504) and attempt < retries:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise
        except Exception as exc:  # noqa: BLE001 - network errors vary
            last = exc
            if attempt < retries:
                time.sleep(1.0 * (attempt + 1))
                continue
            raise
    assert last is not None
    raise last


def get_text(url: str, **kwargs: Any) -> str:
    return http_get(url, **kwargs).decode("utf-8", "replace")


def get_json(url: str, **kwargs: Any) -> Any:
    return json.loads(get_text(url, **kwargs))


def parse_iso(value: object) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (ValueError, TypeError):
        return None


def parse_date(value: object) -> float | None:
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    try:
        dt = parsedate_to_datetime(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (TypeError, ValueError, IndexError):
        return parse_iso(s)


def parse_relative_age(text: str, now: float) -> float | None:
    t = " ".join(text.lower().split())
    m = re.search(r"(\d+)\s*(s|sec|secs|second|seconds|m|min|mins|minute|minutes|h|hr|hour|hours|d|day|days)\s+ago", t)
    if not m:
        return None
    unit = m.group(2)[0]
    mult = {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]
    return now - int(m.group(1)) * mult


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


_LINK_ATTR_RE = re.compile(r"""(?:href|src|content)\s*=\s*["']([^"']+)["']""", re.IGNORECASE)
_RAW_REFERRAL_RE = re.compile(
    r"claude\.ai(?:\\?/|%2[fF])(?:referral|invite)(?:\\?/|%2[fF])[A-Za-z0-9_-]{6,64}",
    re.IGNORECASE,
)


def _page_text(raw: object) -> str:
    s = str(raw or "")
    text = clean_text(s)
    extra = _LINK_ATTR_RE.findall(s)
    extra.extend(_RAW_REFERRAL_RE.findall(s.replace("\\/", "/")))
    if extra:
        text = text + "\n" + "\n".join(extra)
    return text


def _code_snippet_text(
    raw: object, radius: int = 120, max_chars: int = 12000, max_codes: int = 30
) -> str:
    text = _page_text(raw)
    codes = extract_codes(text)
    if not codes:
        return ""
    parts: list[str] = []
    total = 0
    for code in codes[:max_codes]:
        idx = text.find(code)
        if idx >= 0:
            start = max(0, idx - radius)
            end = min(len(text), idx + len(code) + radius)
            piece = " ".join(text[start:end].split())
        else:
            piece = ""
        if piece and total + len(piece) <= max_chars:
            parts.append(piece)
            total += len(piece)
        else:
            parts.append(f"https://claude.ai/referral/{code}")
    return "\n".join(parts)


def parse_feed(xml_text: str, source: str) -> list[Item]:
    """Parse RSS 2.0 / Atom / RDF feeds into Items."""
    try:
        root = ET.fromstring(xml_text.strip())
    except ET.ParseError:
        return []
    items: list[Item] = []
    for el in root.iter():
        if _local(el.tag) not in ("item", "entry"):
            continue
        title = ""
        link = ""
        desc_parts: list[str] = []
        date_text = ""
        author = ""
        for child in el:
            name = _local(child.tag)
            text = "".join(child.itertext())
            if name == "title":
                title = text
            elif name == "link":
                href = (child.attrib.get("href") or "").strip()
                rel = (child.attrib.get("rel") or "alternate").lower()
                if href and (rel == "alternate" or not link):
                    link = link or href
                elif not href and text.strip() and not link:
                    link = text.strip()
            elif name in ("description", "summary", "content", "encoded"):
                desc_parts.append(text)
            elif name in ("pubdate", "published", "updated", "date"):
                if not date_text:
                    date_text = text.strip()
            elif name in ("author", "creator"):
                author = text.strip()
        ts = parse_date(date_text)
        text = "\n".join(p for p in (title, link, *desc_parts) if p)
        if text.strip():
            items.append(Item(source=source, text=text, ts=ts, url=link, author=author))
    return items


# --------------------------------------------------------------------------- #
# 1. claudecoworkcourse.com guest pass directory
# --------------------------------------------------------------------------- #

DIRECTORY_URL = "https://claudecoworkcourse.com/claude-guest-passes"
_DIRECTORY_BAD_STATUS = {"archived", "retired", "expired", "dead", "claimed"}


def parse_directory_page(page: str, now: float) -> list[Item]:
    entries: list[tuple[str, float | None, str]] = []
    match = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', page, re.DOTALL)
    if match:
        try:
            data = json.loads(match.group(1))
            props = (data.get("props") or {}).get("pageProps") or {}
            for key, default_status in (("codes", "active"), ("unverifiedCodes", "unverified")):
                for entry in props.get(key) or []:
                    if not isinstance(entry, dict):
                        continue
                    status = str(entry.get("directory_status") or default_status)
                    if status.lower() in _DIRECTORY_BAD_STATUS:
                        continue
                    url = str(entry.get("referral_url") or "")
                    if not url:
                        continue
                    entries.append((url, parse_iso(entry.get("created_at")), status))
        except (ValueError, TypeError, AttributeError):
            entries = []
    if not entries:
        # Fallback: server-rendered table (older page layout).
        for row in re.findall(r"<tr\b[^>]*>(.*?)</tr>", page, re.DOTALL | re.IGNORECASE):
            cells = re.findall(r"<td\b[^>]*>(.*?)</td>", row, re.DOTALL | re.IGNORECASE)
            if len(cells) < 4:
                continue
            status = clean_text(cells[1]).strip().lower()
            if status not in ("live", "active", "unverified"):
                continue
            ts = parse_relative_age(clean_text(cells[3]), now)
            entries.append((clean_text(cells[0]), ts, status))
    items: list[Item] = []
    for url, ts, status in entries:
        if extract_codes(url, strict=True):
            items.append(
                Item(
                    source="directory:claudecoworkcourse",
                    text=url,
                    ts=ts,
                    url=url,
                    strict=True,
                )
            )
    return items


def fetch_directory(now: float, env: Mapping[str, str]) -> list[Item]:
    page = get_text(DIRECTORY_URL, timeout=25, headers={"Accept": "text/html"})
    return parse_directory_page(page, now)


# --------------------------------------------------------------------------- #
# 2. Reddit via Arctic Shift (public mirror, no credentials)
# --------------------------------------------------------------------------- #

ARCTIC_BASE = "https://arctic-shift.photon-reddit.com/api"
DEFAULT_SUBREDDITS = [
    "ClaudeAI",
    "ClaudeCode",
    "Anthropic",
    "claude",
    "ClaudePro",
    "Claudeopus",
    "Referrallinks",
    "referralcodes",
    "Referral",
    "ReferralLinks",
    "vibecoding",
    "Freebies",
    "freemediaheckyeah",
]


def fetch_reddit_arctic(now: float, env: Mapping[str, str]) -> list[Item]:
    raw_subs = env.get("REDDIT_SUBREDDITS", "")
    subs = [s.strip().removeprefix("r/").strip("/") for s in raw_subs.split(",") if s.strip()]
    if not subs:
        subs = list(DEFAULT_SUBREDDITS)
    after = int(now) - 3600
    tasks: list[tuple[str, str, dict[str, Any]]] = []
    for sub in subs:
        tasks.append((sub, "posts", {"subreddit": sub, "limit": 25, "sort": "desc"}))
        tasks.append(
            (sub, "comments", {"subreddit": sub, "limit": 50, "sort": "desc", "after": after})
        )
    for sub in subs[:6]:
        tasks.append(
            (
                sub,
                "comments",
                {
                    "subreddit": sub,
                    "body": "claude.ai/referral",
                    "limit": 25,
                    "sort": "desc",
                    "after": after,
                },
            )
        )

    def run(task: tuple[str, str, dict[str, Any]]) -> tuple[str, str, list[dict[str, Any]] | None, str | None]:
        sub, kind, params = task
        endpoint = f"{ARCTIC_BASE}/{'posts' if kind == 'posts' else 'comments'}/search"
        url = f"{endpoint}?{urllib.parse.urlencode(params)}"
        try:
            data = get_json(url, timeout=35, headers={"Accept": "application/json"}, retries=1)
            if not isinstance(data, dict) or data.get("error"):
                return sub, kind, None, str((data or {}).get("error") if isinstance(data, dict) else "bad response")
            rows = data.get("data")
            return sub, kind, rows if isinstance(rows, list) else [], None
        except Exception as exc:  # noqa: BLE001
            return sub, kind, None, str(exc)

    items: list[Item] = []
    errors: list[str] = []
    seen_keys: set[str] = set()
    with ThreadPoolExecutor(max_workers=int(env.get("ARCTIC_WORKERS", "3"))) as pool:
        futures = [pool.submit(run, task) for task in tasks]
        for fut in as_completed(futures):
            sub, kind, rows, err = fut.result()
            if err:
                errors.append(f"r/{sub}({kind}): {err}")
                continue
            for row in rows or []:
                if not isinstance(row, dict):
                    continue
                row_id = f"{kind}:{row.get('id', '')}"
                if row_id in seen_keys:
                    continue
                seen_keys.add(row_id)
                if kind == "posts":
                    if row.get("removed_by_category") or row.get("selftext") in ("[removed]", "[deleted]"):
                        continue
                    text = "\n".join(str(row.get(k) or "") for k in ("title", "selftext", "url"))
                    ts = float(row.get("created_utc") or 0) or None
                    permalink = str(row.get("permalink") or "")
                    url = f"https://www.reddit.com{permalink}" if permalink else ""
                    author = str(row.get("author") or "")
                    label = "posts"
                else:
                    body = str(row.get("body") or "")
                    if body in ("[removed]", "[deleted]") or row.get("removed_by_category"):
                        continue
                    text = body
                    ts = float(row.get("created_utc") or 0) or None
                    permalink = str(row.get("permalink") or "")
                    url = f"https://www.reddit.com{permalink}" if permalink else ""
                    author = str(row.get("author") or "")
                    label = "comments"
                items.append(
                    Item(
                        source=f"reddit_arctic:r/{sub}:{label}",
                        text=text,
                        ts=ts,
                        url=url,
                        author=author,
                    )
                )
    if not items and errors:
        raise RuntimeError("; ".join(errors[:3]))
    return items


# --------------------------------------------------------------------------- #
# 3. Hacker News (Algolia)
# --------------------------------------------------------------------------- #

def fetch_hackernews(now: float, env: Mapping[str, str]) -> list[Item]:
    items: list[Item] = []
    errors: list[str] = []
    for query in ("claude.ai/referral", "claude.ai/invite"):
        params = {
            "query": query,
            "tags": "(story,comment)",
            "hitsPerPage": "100",
            "numericFilters": f"created_at_i>{int(now) - 7200}",
        }
        url = f"https://hn.algolia.com/api/v1/search_by_date?{urllib.parse.urlencode(params)}"
        try:
            data = get_json(url, timeout=20)
        except Exception as exc:  # noqa: BLE001
            errors.append(str(exc))
            continue
        for hit in data.get("hits") or []:
            text = "\n".join(str(hit.get(k) or "") for k in ("title", "url", "story_text", "comment_text"))
            if not text.strip():
                continue
            ts_raw = hit.get("created_at_i") or parse_iso(hit.get("created_at"))
            ts = float(ts_raw) if ts_raw is not None else None
            items.append(
                Item(
                    source="hackernews",
                    text=text,
                    ts=ts,
                    url=f"https://news.ycombinator.com/item?id={hit.get('objectID')}",
                    author=str(hit.get("author") or ""),
                )
            )
    if not items and errors:
        raise RuntimeError("; ".join(errors[:2]))
    return items


# --------------------------------------------------------------------------- #
# 4. GitHub issues, PRs & code search
# --------------------------------------------------------------------------- #

GITHUB_ISSUE_QUERIES = [
    '"claude.ai/referral"',
    '"claude.ai/invite"',
    "claude.ai/referral guest pass",
]
GITHUB_CODE_QUERIES = [
    '"claude.ai/referral"',
    '"claude.ai/referral/"',
    '"claude.ai/referral" language:markdown',
    "claude_code_guest_pass",
]
GITHUB_ISSUE_SEARCH_DELAY = 1.5
GITHUB_CODE_SEARCH_DELAY = 3.0
GITHUB_COMMENT_LIMIT = 40
GITHUB_CODE_RAW_LIMIT = 50
GITHUB_CODE_RAW_DELAY = 0.2

_GH_TOKEN: str | None = None


def _gh_binary() -> str:
    found = shutil.which("gh")
    if found:
        return found
    for candidate in ("~/.local/bin/gh", "/usr/local/bin/gh", "/usr/bin/gh"):
        path = os.path.expanduser(candidate)
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return "gh"


def _github_token(env: Mapping[str, str]) -> str | None:
    global _GH_TOKEN
    token = env.get("GITHUB_TOKEN", "").strip()
    if token:
        return token
    if _GH_TOKEN:
        return _GH_TOKEN
    try:
        proc = subprocess.run(
            [_gh_binary(), "auth", "token"], capture_output=True, text=True, timeout=15
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode == 0 and proc.stdout.strip():
        _GH_TOKEN = proc.stdout.strip()
        return _GH_TOKEN
    return None


def _github_headers(token: str | None, accept: str = "application/vnd.github+json") -> dict[str, str]:
    headers = {"Accept": accept, "X-GitHub-Api-Version": "2022-11-28"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def fetch_github(now: float, env: Mapping[str, str]) -> list[Item]:
    token = _github_token(env)
    headers = _github_headers(token)
    items: list[Item] = []
    errors: list[str] = []
    pending_comments: list[str] = []
    comment_done: set[str] = set()
    for qi, query in enumerate(GITHUB_ISSUE_QUERIES):
        if qi:
            time.sleep(GITHUB_ISSUE_SEARCH_DELAY)
        params = {"q": query, "sort": "created", "order": "desc", "per_page": "50"}
        url = f"https://api.github.com/search/issues?{urllib.parse.urlencode(params)}"
        try:
            data = get_json(url, headers=headers, timeout=25)
        except Exception as exc:  # noqa: BLE001
            errors.append(str(exc))
            if isinstance(exc, urllib.error.HTTPError) and exc.code in (403, 429):
                break
            continue
        for issue in data.get("items") or []:
            text = "\n".join(
                str(issue.get(k) or "") for k in ("title", "body")
            )
            if text.strip():
                items.append(
                    Item(
                        source="github",
                        text=text,
                        ts=parse_iso(issue.get("created_at")),
                        url=str(issue.get("html_url") or ""),
                        author=str((issue.get("user") or {}).get("login") or ""),
                    )
                )
            comments_url = str(issue.get("comments_url") or "")
            if (
                not token
                or len(pending_comments) >= GITHUB_COMMENT_LIMIT
                or not issue.get("comments")
                or not comments_url
                or comments_url in comment_done
            ):
                continue
            comment_done.add(comments_url)
            pending_comments.append(comments_url)

    def fetch_comments(comments_url: str) -> tuple[str, Any, str | None]:
        sep = "&" if "?" in comments_url else "?"
        try:
            data = get_json(f"{comments_url}{sep}per_page=100", headers=headers, timeout=25)
        except Exception as exc:  # noqa: BLE001
            return comments_url, None, str(exc)
        return comments_url, data, None

    if pending_comments:
        with ThreadPoolExecutor(max_workers=4) as pool:
            for _url, comments, err in pool.map(fetch_comments, pending_comments):
                if err:
                    errors.append(err)
                    continue
                for comment in comments if isinstance(comments, list) else []:
                    body = str(comment.get("body") or "")
                    if not body.strip():
                        continue
                    items.append(
                        Item(
                            source="github",
                            text=body,
                            ts=parse_iso(comment.get("created_at")),
                            url=str(comment.get("html_url") or ""),
                            author=str((comment.get("user") or {}).get("login") or ""),
                        )
                    )
    if not items and errors:
        raise RuntimeError("; ".join(errors[:2]))
    return items


def _load_seen_codes(env: Mapping[str, str]) -> set[str]:
    path = env.get("STATE_PATH", "").strip() or "state/seen.json"
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (FileNotFoundError, ValueError, OSError):
        return set()
    seen = data.get("seen") if isinstance(data, dict) else None
    return set(seen.keys()) if isinstance(seen, dict) else set()


def fetch_github_code(now: float, env: Mapping[str, str]) -> list[Item]:
    token = _github_token(env)
    if not token:
        return []
    headers = _github_headers(token, "application/vnd.github.text-match+json")
    seen_codes = _load_seen_codes(env)
    items: list[Item] = []
    errors: list[str] = []
    raw_left = GITHUB_CODE_RAW_LIMIT
    raw_done: set[tuple[str, str]] = set()
    entries: list[tuple[str, str, str, str | None]] = []
    for qi, query in enumerate(GITHUB_CODE_QUERIES):
        if qi:
            time.sleep(GITHUB_CODE_SEARCH_DELAY)
        params = {"q": query, "per_page": "100", "page": "1"}
        url = f"https://api.github.com/search/code?{urllib.parse.urlencode(params)}"
        try:
            data = get_json(url, headers=headers, timeout=25)
        except Exception as exc:  # noqa: BLE001
            errors.append(str(exc))
            if isinstance(exc, urllib.error.HTTPError) and exc.code in (403, 429):
                break
            continue
        remaining_queries = len(GITHUB_CODE_QUERIES) - qi
        query_budget = max(1, raw_left // remaining_queries) if raw_left > 0 else 0
        for result in (data or {}).get("items") or []:
            repo = str((result.get("repository") or {}).get("full_name") or "")
            path = str(result.get("path") or "")
            fragments = "\n".join(
                str(tm.get("fragment") or "")
                for tm in result.get("text_matches") or []
                if isinstance(tm, dict)
            )
            frag_codes = extract_codes(fragments)
            raw_url: str | None = None
            key = (repo, path)
            if repo and path and key not in raw_done:
                raw_done.add(key)
                if not (frag_codes and all(code in seen_codes for code in frag_codes)):
                    if raw_left > 0 and query_budget > 0:
                        raw_left -= 1
                        query_budget -= 1
                        raw_url = (
                            f"https://raw.githubusercontent.com/{repo}/HEAD/"
                            f"{urllib.parse.quote(path, safe='/')}"
                        )
            entries.append(
                (
                    repo,
                    str(result.get("html_url") or ""),
                    fragments,
                    raw_url,
                )
            )

    raw_texts: dict[str, str] = {}

    def fetch_raw(raw_url: str) -> tuple[str, str | None, str | None]:
        try:
            body = get_text(
                raw_url, timeout=20, headers={"Accept": "text/plain"}, retries=0
            )
        except Exception as exc:  # noqa: BLE001
            return raw_url, None, str(exc)
        time.sleep(GITHUB_CODE_RAW_DELAY)
        return raw_url, body, None

    raw_urls = list(dict.fromkeys(raw_url for _repo, _url, _frag, raw_url in entries if raw_url))
    if raw_urls:
        with ThreadPoolExecutor(max_workers=4) as pool:
            for raw_url, body, err in pool.map(fetch_raw, raw_urls):
                if err:
                    errors.append(f"raw {raw_url}: {err}")
                    continue
                raw_texts[raw_url] = body or ""
    for repo, html_url, fragments, raw_url in entries:
        raw_text = raw_texts.get(raw_url, "") if raw_url else ""
        combined = "\n".join(part for part in (fragments, raw_text) if part)
        text = _code_snippet_text(combined) if combined else ""
        if not text:
            continue
        items.append(
            Item(
                source="github_code",
                text=text,
                ts=now,
                url=html_url,
                author=repo,
            )
        )
    if not items and errors:
        raise RuntimeError("; ".join(errors[:2]))
    return items


# --------------------------------------------------------------------------- #
# 5. Bluesky searchPosts (public AppView or authenticated)
# --------------------------------------------------------------------------- #

def _bluesky_items(posts: list[dict[str, Any]], source: str) -> list[Item]:
    items: list[Item] = []
    for post in posts:
        rec = post.get("record") or {}
        parts = [str(rec.get("text") or "")]
        for facet in rec.get("facets") or []:
            for feat in (facet or {}).get("features") or []:
                uri = feat.get("uri") if isinstance(feat, dict) else None
                if uri:
                    parts.append(str(uri))
        embed = post.get("embed") or {}
        external = embed.get("external") if isinstance(embed, dict) else None
        if isinstance(external, dict) and external.get("uri"):
            parts.append(str(external["uri"]))
        author = str((post.get("author") or {}).get("handle") or "")
        rkey = str(post.get("uri") or "").rsplit("/", 1)[-1]
        url = f"https://bsky.app/profile/{author}/post/{rkey}" if author and rkey else ""
        ts = parse_iso(rec.get("createdAt")) or parse_iso(post.get("indexedAt"))
        items.append(Item(source=source, text="\n".join(parts), ts=ts, url=url, author=author))
    return items


def fetch_bluesky(now: float, env: Mapping[str, str]) -> list[Item]:
    handle = env.get("BLUESKY_HANDLE", "").strip()
    password = env.get("BLUESKY_APP_PASSWORD", "").strip()
    auth: str | None = None
    if handle and password:
        body = json.dumps({"identifier": handle, "password": password}).encode()
        session = json.loads(
            get_text(
                "https://bsky.social/xrpc/com.atproto.server.createSession",
                method="POST",
                data=body,
                headers={"Content-Type": "application/json"},
                timeout=20,
            )
        )
        auth = session.get("accessJwt")
    base = (
        "https://bsky.social/xrpc/app.bsky.feed.searchPosts"
        if auth
        else "https://api.bsky.app/xrpc/app.bsky.feed.searchPosts"
    )
    headers = {"Accept": "application/json"}
    if auth:
        headers["Authorization"] = f"Bearer {auth}"
    items: list[Item] = []
    errors: list[str] = []
    for query in ("claude.ai/referral", "claude.ai/invite"):
        params = {"q": query, "sort": "latest", "limit": "100"}
        url = f"{base}?{urllib.parse.urlencode(params)}"
        try:
            data = get_json(url, headers=headers, timeout=25)
        except Exception as exc:  # noqa: BLE001
            errors.append(str(exc))
            continue
        items.extend(_bluesky_items(data.get("posts") or [], "bluesky"))
    if not items and errors:
        raise RuntimeError("; ".join(errors[:2]))
    return items


# --------------------------------------------------------------------------- #
# 6. Mastodon / Fediverse
# --------------------------------------------------------------------------- #

MASTODON_INSTANCES = ["mastodon.social", "hachyderm.io", "fosstodon.org", "mstdn.social", "infosec.exchange", "mas.to"]
MASTODON_TAGS = ["claude", "claudeai", "claudecode"]
MASTODON_SEARCH_HOSTS = ["mastodon.social", "hachyderm.io"]


def _masto_status_item(status: dict[str, Any], source: str) -> Item:
    text = "\n".join(
        str(status.get(k) or "") for k in ("content", "url", "uri", "spoiler_text")
    )
    return Item(
        source=source,
        text=text,
        ts=parse_iso(status.get("created_at")),
        url=str(status.get("url") or status.get("uri") or ""),
        author=str((status.get("account") or {}).get("acct") or ""),
    )


def fetch_mastodon(now: float, env: Mapping[str, str]) -> list[Item]:
    tasks: list[tuple[str, str]] = []
    for host in MASTODON_INSTANCES:
        for tag in MASTODON_TAGS:
            tasks.append((host, f"https://{host}/api/v1/timelines/tag/{urllib.parse.quote(tag)}?limit=40"))
    for host in MASTODON_SEARCH_HOSTS:
        q = urllib.parse.quote("claude.ai/referral")
        tasks.append((host, f"https://{host}/api/v2/search?q={q}&type=statuses&limit=20&resolve=false"))

    def run(task: tuple[str, str]) -> tuple[str, list[dict[str, Any]] | None, str | None]:
        host, url = task
        try:
            data = get_json(url, timeout=20, headers={"Accept": "application/json"})
            if isinstance(data, list):
                return host, data, None
            if isinstance(data, dict):
                return host, data.get("statuses") or [], None
            return host, [], None
        except Exception as exc:  # noqa: BLE001
            return host, None, str(exc)

    items: list[Item] = []
    errors: list[str] = []
    with ThreadPoolExecutor(max_workers=6) as pool:
        for host, statuses, err in pool.map(run, tasks):
            if err:
                errors.append(f"{host}: {err}")
                continue
            for status in statuses or []:
                if isinstance(status, dict):
                    items.append(_masto_status_item(status, f"mastodon:{host}"))
    if not items and errors:
        raise RuntimeError("; ".join(errors[:3]))
    return items


# --------------------------------------------------------------------------- #
# 7. Lemmy
# --------------------------------------------------------------------------- #

LEMMY_HOSTS = ["lemmy.world", "lemmy.ml", "programming.dev", "sh.itjust.works"]


def fetch_lemmy(now: float, env: Mapping[str, str]) -> list[Item]:
    hosts = [h.strip() for h in env.get("LEMMY_HOSTS", "").split(",") if h.strip()] or LEMMY_HOSTS
    items: list[Item] = []
    errors: list[str] = []
    for host in hosts:
        params = {"q": "claude.ai/referral", "type_": "All", "sort": "New", "limit": "20"}
        url = f"https://{host}/api/v3/search?{urllib.parse.urlencode(params)}"
        try:
            data = get_json(url, timeout=15)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{host}: {exc}")
            continue
        if not isinstance(data, dict):
            continue
        for wrapped in data.get("posts") or []:
            post = wrapped.get("post") or {}
            text = "\n".join(str(post.get(k) or "") for k in ("name", "body", "url"))
            if not text.strip():
                continue
            items.append(
                Item(
                    source=f"lemmy:{host}",
                    text=text,
                    ts=parse_iso(post.get("published")),
                    url=str(post.get("ap_id") or f"https://{host}/post/{post.get('id')}"),
                    author=str((wrapped.get("creator") or {}).get("name") or ""),
                )
            )
        for wrapped in data.get("comments") or []:
            comment = wrapped.get("comment") or {}
            text = str(comment.get("content") or "")
            if not text.strip():
                continue
            items.append(
                Item(
                    source=f"lemmy:{host}",
                    text=text,
                    ts=parse_iso(comment.get("published")),
                    url=str(comment.get("ap_id") or f"https://{host}/comment/{comment.get('id')}"),
                    author=str((wrapped.get("creator") or {}).get("name") or ""),
                )
            )
    if not items and errors:
        raise RuntimeError("; ".join(errors[:2]))
    return items


# --------------------------------------------------------------------------- #
# 8. Lobsters
# --------------------------------------------------------------------------- #

def fetch_lobsters(now: float, env: Mapping[str, str]) -> list[Item]:
    data = get_json("https://lobste.rs/newest.json", timeout=20)
    items: list[Item] = []
    for story in data if isinstance(data, list) else []:
        text = "\n".join(str(story.get(k) or "") for k in ("title", "url", "description"))
        if not text.strip():
            continue
        items.append(
            Item(
                source="lobsters:stories",
                text=text,
                ts=parse_iso(story.get("created_at")),
                url=str(story.get("short_id_url") or story.get("url") or ""),
                author=str(story.get("submitter_user") or ""),
            )
        )
    try:
        feed = get_text("https://lobste.rs/comments.rss", timeout=20)
        items.extend(parse_feed(feed, "lobsters:comments"))
    except Exception:  # noqa: BLE001 - stories already succeeded
        pass
    return items


# --------------------------------------------------------------------------- #
# 9. 4chan catalog
# --------------------------------------------------------------------------- #

def fetch_fourchan(now: float, env: Mapping[str, str]) -> list[Item]:
    boards = [b.strip() for b in env.get("FOURCHAN_BOARDS", "").split(",") if b.strip()] or [
        "g",
        "biz",
        "sci",
        "a",
    ]
    items: list[Item] = []
    errors: list[str] = []
    for board in boards:
        try:
            pages = get_json(f"https://a.4cdn.org/{board}/catalog.json", timeout=20)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"/{board}/: {exc}")
            continue
        for page in pages if isinstance(pages, list) else []:
            for thread in (page or {}).get("threads") or []:
                com = str(thread.get("com") or "")
                sub = str(thread.get("sub") or "")
                text = f"{sub}\n{com}"
                low = text.lower()
                if "claude" not in low and "referral" not in low:
                    continue
                no = thread.get("no")
                items.append(
                    Item(
                        source=f"fourchan:{board}",
                        text=text,
                        ts=float(thread["time"]) if thread.get("time") else None,
                        url=f"https://boards.4chan.org/{board}/thread/{no}" if no else "",
                        author=str(thread.get("name") or ""),
                    )
                )
    if not items and errors:
        raise RuntimeError("; ".join(errors[:2]))
    return items


# --------------------------------------------------------------------------- #
# 10. Telegram public channel previews (t.me/s/<channel>)
# --------------------------------------------------------------------------- #

def parse_telegram_page(page: str, channel: str) -> list[Item]:
    items: list[Item] = []
    blocks = re.split(r'<div class="tgme_widget_message\s', page)[1:]
    for block in blocks:
        time_match = re.search(r'<time[^>]+datetime="([^"]+)"', block)
        text_match = re.search(
            r'<div class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>', block, re.DOTALL
        )
        post_match = re.search(r'data-post="([^"]+)"', block)
        if not text_match and "claude.ai" not in block.lower():
            continue
        parts = [text_match.group(1) if text_match else ""]
        parts.extend(re.findall(r'href="([^"]+)"', block))
        text = "\n".join(p for p in parts if p)
        url = f"https://t.me/{post_match.group(1)}" if post_match else f"https://t.me/s/{channel}"
        items.append(
            Item(
                source=f"telegram:{channel}",
                text=text,
                ts=parse_iso(time_match.group(1)) if time_match else None,
                url=url,
            )
        )
    return items


BROWSER_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
TCO_MAX_RESOLUTIONS = 10
_TCO_RE = re.compile(r"https?://t\.co/[A-Za-z0-9]+")
_TCO_REFERRAL_RE = re.compile(
    r"(?:https?://)?(?:www\.)?claude\.ai/(?:referral|invite)/[A-Za-z0-9_-]{6,64}",
    re.IGNORECASE,
)


def _resolve_tco(url: str) -> str | None:
    try:
        body = http_get(
            url,
            timeout=10,
            headers={"User-Agent": BROWSER_UA, "Accept": "text/html"},
            retries=0,
        )
    except Exception:  # noqa: BLE001 - resolution failures are ignored
        return None
    text = body.decode("utf-8", "replace").replace("\\/", "/")
    match = _TCO_REFERRAL_RE.search(text)
    if not match:
        return None
    found = match.group(0)
    return found if found.lower().startswith("http") else f"https://{found}"


def resolve_tco_items(items: list[Item], max_resolutions: int = TCO_MAX_RESOLUTIONS) -> list[Item]:
    resolved: dict[str, str | None] = {}
    remaining = max_resolutions
    for item in items:
        for url in dict.fromkeys(_TCO_RE.findall(item.text)):
            if url not in resolved:
                if remaining <= 0:
                    continue
                remaining -= 1
                resolved[url] = _resolve_tco(url)
            referral = resolved[url]
            if referral and referral not in item.text:
                item.text = f"{item.text}\n{referral}"
    return items


def fetch_telegram(now: float, env: Mapping[str, str]) -> list[Item]:
    raw = env.get("TELEGRAM_CHANNELS", "").strip() or "claudereferrallinks,aiatmax"
    channels = [c.strip().strip("/") for c in raw.split(",") if c.strip()]
    items: list[Item] = []
    errors: list[str] = []
    for channel in channels:
        try:
            page = get_text(f"https://t.me/s/{urllib.parse.quote(channel)}", timeout=20, headers={"Accept": "text/html"})
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{channel}: {exc}")
            continue
        items.extend(parse_telegram_page(page, channel))
    if not items and errors:
        raise RuntimeError("; ".join(errors[:2]))
    return resolve_tco_items(items)


# --------------------------------------------------------------------------- #
# 10b. Telegram closed-preview channels via per-message embed pages
# --------------------------------------------------------------------------- #

TG_STATE_PATH = "state/tg_state.json"


def _load_tg_state(path: str | None = None) -> dict[str, int]:
    path = TG_STATE_PATH if path is None else path
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (FileNotFoundError, ValueError, OSError):
        return {}
    if not isinstance(data, dict):
        return {}
    state: dict[str, int] = {}
    for channel, value in data.items():
        try:
            state[str(channel)] = int(value)
        except (TypeError, ValueError):
            continue
    return state


def _save_tg_state(state: dict[str, int], path: str | None = None) -> None:
    path = TG_STATE_PATH if path is None else path
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=1, sort_keys=True)
    os.replace(tmp, path)


def _parse_embed_channels(raw: str) -> list[tuple[str, int]]:
    channels: list[tuple[str, int]] = []
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry:
            continue
        channel, sep, start = entry.partition(":")
        channel = channel.strip().lstrip("@").strip("/")
        if not sep or not channel:
            continue
        try:
            start_id = int(start.strip())
        except ValueError:
            continue
        channels.append((channel, start_id))
    return channels


def parse_telegram_embed_page(page: str, channel: str, mid: int) -> Item | None:
    text_match = re.search(
        r'<div class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>', page, re.DOTALL
    )
    if not text_match:
        return None
    raw_text = text_match.group(1)
    text = clean_text(raw_text).strip()
    extra = [href for href in re.findall(r'href="([^"]+)"', raw_text) if href not in text]
    if extra:
        text = "\n".join([text, *extra]) if text else "\n".join(extra)
    if not text:
        return None
    time_match = re.search(r'<time[^>]+datetime="([^"]+)"', page)
    return Item(
        source=f"telegram_embed:{channel}",
        text=text,
        ts=parse_iso(time_match.group(1)) if time_match else None,
        url=f"https://t.me/{channel}/{mid}",
    )


def fetch_telegram_embed(now: float, env: Mapping[str, str]) -> list[Item]:
    raw = env.get("TELEGRAM_EMBED_CHANNELS", "").strip()
    if not raw:
        raise SkipSource("TELEGRAM_EMBED_CHANNELS not set")
    channels = _parse_embed_channels(raw)
    if not channels:
        return []
    state = _load_tg_state()
    items: list[Item] = []
    errors: list[str] = []
    for channel, start_id in channels:
        last = state.get(channel, start_id)
        highest = last
        for mid in range(last + 1, last + 25):
            url = f"https://t.me/{urllib.parse.quote(channel)}/{mid}?embed=1"
            try:
                page = get_text(url, timeout=15, headers={"Accept": "text/html"})
            except urllib.error.HTTPError as exc:
                exc.close()
                break
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{channel}/{mid}: {exc}")
                break
            if f"/{channel.lower()}/{mid}" not in page.lower():
                if mid - last > 6:
                    break
                continue
            highest = max(highest, mid)
            item = parse_telegram_embed_page(page, channel, mid)
            if item is not None:
                items.append(item)
        state[channel] = highest
    _save_tg_state(state)
    if not items and errors:
        raise RuntimeError("; ".join(errors[:2]))
    return resolve_tco_items(items)


# --------------------------------------------------------------------------- #
# 11. RSS / Atom feeds (NodeLoc, Linux.do, V2EX, extras, news search)
# --------------------------------------------------------------------------- #

DEFAULT_RSS_FEEDS = [
    "https://www.nodeloc.com/latest.rss",
    "https://linux.do/latest.rss",
    "https://www.v2ex.com/index.xml",
]
NEWS_RSS_FEEDS = [
    "https://news.google.com/rss/search?q=%22claude.ai%2Freferral%22&hl=en-US&gl=US&ceid=US:en",
    "https://www.bing.com/news/search?q=%22claude.ai%2Freferral%22&format=rss",
]


def _fetch_feeds(feeds: list[str], prefix: str, env: Mapping[str, str]) -> list[Item]:
    items: list[Item] = []
    errors: list[str] = []
    if not feeds:
        return items

    def one(feed: str) -> tuple[str, list[Item] | None, str | None]:
        try:
            text = get_text(feed, timeout=20, headers={"Accept": "application/rss+xml, application/xml, text/xml, */*"})
            host = urllib.parse.urlparse(feed).netloc or "feed"
            return feed, parse_feed(text, f"{prefix}:{host}"), None
        except Exception as exc:  # noqa: BLE001
            return feed, None, str(exc)

    with ThreadPoolExecutor(max_workers=4) as pool:
        for feed, parsed, err in pool.map(one, feeds):
            if err:
                errors.append(f"{feed}: {err}")
                continue
            items.extend(parsed or [])
    if not items and errors and len(errors) == len(feeds):
        raise RuntimeError("; ".join(errors[:2]))
    return items


def fetch_rss(now: float, env: Mapping[str, str]) -> list[Item]:
    feeds = list(DEFAULT_RSS_FEEDS)
    feeds.extend(u.strip() for u in env.get("EXTRA_RSS_FEEDS", "").split(",") if u.strip())
    return _fetch_feeds(feeds, "rss", env)


def fetch_news_rss(now: float, env: Mapping[str, str]) -> list[Item]:
    feeds = list(NEWS_RSS_FEEDS)
    feeds.extend(u.strip() for u in env.get("EXTRA_NEWS_FEEDS", "").split(",") if u.strip())
    return _fetch_feeds(feeds, "news_rss", env)


# --------------------------------------------------------------------------- #
# 12. X / Reddit keyword search via Weir (optional, budgeted)
# --------------------------------------------------------------------------- #

WEIR_API_BASE = "https://api.weirapp.io/v1"
WEIR_USAGE_URL = f"{WEIR_API_BASE}/usage"
WEIR_X_URL = f"{WEIR_API_BASE}/x/search"
WEIR_REDDIT_URL = f"{WEIR_API_BASE}/reddit/search"
WEIR_STATE_PATH = "state/weir_budget.json"
WEIR_X_LIMIT = 20
WEIR_REDDIT_LIMIT = 20
WEIR_X_RESULT_COST = 1
WEIR_REDDIT_RESULT_COST = 3
# Weir serves free accounts in use order; past 50 searches/24h an account only
# gets leftover capacity. 30-minute gaps = 48 searches/day, inside the good group.
WEIR_X_GAP_SECONDS = 30 * 60.0
WEIR_REDDIT_GAP_SECONDS = 24 * 60 * 60.0
WEIR_X_WINDOW_SECONDS = 60 * 60.0
WEIR_X_OVERLAP_SECONDS = 10 * 60.0
WEIR_MAX_PAGES = 5
WEIR_RETRY_DEFAULT_SECONDS = 30 * 60.0
WEIR_COOLDOWN_402_SECONDS = 24 * 60 * 60.0
WEIR_COOLDOWN_403_SECONDS = 6 * 60 * 60.0


def _load_weir_state(path: str | None = None) -> dict[str, Any]:
    path = WEIR_STATE_PATH if path is None else path
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (FileNotFoundError, ValueError, OSError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_weir_state(state: dict[str, Any], path: str | None = None) -> None:
    path = WEIR_STATE_PATH if path is None else path
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=1, sort_keys=True)
    os.replace(tmp, path)


def _weir_number(state: Mapping[str, Any], key: str) -> float:
    try:
        value = float(state.get(key) or 0)
    except (TypeError, ValueError):
        return 0.0
    return value if math.isfinite(value) else 0.0


def _weir_retry_after(exc: Exception, now: float) -> float | None:
    headers = getattr(exc, "headers", None)
    if headers is None or not hasattr(headers, "get"):
        return None
    raw = headers.get("Retry-After") or headers.get("retry-after")
    if not raw:
        return None
    raw = str(raw).strip()
    try:
        seconds = float(raw)
    except ValueError:
        try:
            dt = parsedate_to_datetime(raw)
        except (TypeError, ValueError, IndexError):
            return None
        if dt is None:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        seconds = dt.timestamp() - now
    if not math.isfinite(seconds):
        return None
    return max(0.0, seconds)


def _weir_error_reason(exc: urllib.error.HTTPError) -> str:
    try:
        raw = exc.read(4096)
    except Exception:  # noqa: BLE001 - error body is best effort
        return ""
    if not raw:
        return ""
    try:
        payload = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        return ""
    if not isinstance(payload, dict):
        return ""
    error = payload.get("error")
    if not isinstance(error, dict):
        return ""
    details = error.get("details")
    reason = details.get("reason") if isinstance(details, dict) else None
    if not reason:
        reason = error.get("code")
    return str(reason or "").strip().lower()


def _weir_note_http_error(
    state: dict[str, Any], exc: urllib.error.HTTPError, now: float, scope: str = "x"
) -> None:
    code = int(getattr(exc, "code", 0) or 0)
    until = 0.0
    if code == 429:
        retry = _weir_retry_after(exc, now)
        until = now + (retry if retry is not None else WEIR_RETRY_DEFAULT_SECONDS)
    elif code == 402:
        reset = parse_iso(state.get("resets_at"))
        until = reset if reset is not None and reset > now else now + WEIR_COOLDOWN_402_SECONDS
    elif code == 403:
        until = now + WEIR_COOLDOWN_403_SECONDS
    if _weir_error_reason(exc) == "reddit_refusing":
        until = max(until, now + 24 * 60 * 60.0)
    if until > 0:
        key = "reddit_cooldown_until" if scope == "reddit" and code != 402 else "cooldown_until"
        state[key] = max(_weir_number(state, key), until)
        _save_weir_state(state)


def _weir_http_json(
    url: str,
    *,
    headers: Mapping[str, str],
    state: dict[str, Any],
    now: float,
    method: str = "GET",
    data: bytes | None = None,
    timeout: float = 30,
    scope: str = "x",
) -> tuple[Any, dict[str, str]]:
    response_headers: dict[str, str] = {}
    try:
        body = http_get(
            url,
            method=method,
            headers=headers,
            data=data,
            timeout=timeout,
            retries=0,
            headers_out=response_headers,
        )
    except urllib.error.HTTPError as exc:
        _weir_note_http_error(state, exc, now, scope)
        raise
    try:
        payload = json.loads(body.decode("utf-8", "replace"))
    except ValueError as exc:
        raise RuntimeError(f"weir: invalid JSON from {url}: {exc}") from exc
    return payload, response_headers


def _weir_fetch_usage(
    headers: Mapping[str, str], state: dict[str, Any], now: float
) -> tuple[int, Any]:
    data, _headers = _weir_http_json(
        WEIR_USAGE_URL, headers=headers, state=state, now=now, timeout=20, scope="usage"
    )
    grant = ((data or {}).get("data") or {}).get("freeGrant") if isinstance(data, dict) else None
    if not isinstance(grant, dict):
        raise RuntimeError("weir: usage response missing freeGrant")
    remaining = grant.get("remaining")
    if isinstance(remaining, bool) or not isinstance(remaining, (int, float)):
        raise RuntimeError("weir: usage response missing freeGrant.remaining")
    return int(remaining), grant.get("resetsAt")


def _weir_prepare_budget(
    state: dict[str, Any], remaining: int, resets_raw: Any, now: float
) -> None:
    day = time.strftime("%Y-%m-%d", time.gmtime(now))
    if state.get("day") != day:
        state["day"] = day
        state["spent"] = 0
    spent = int(_weir_number(state, "spent"))
    if resets_raw is None:
        resets_raw = state.get("resets_at")
    else:
        state["resets_at"] = resets_raw
    resets_at = parse_iso(resets_raw)
    days_left = max(1, math.ceil((resets_at - now) / 86400.0)) if resets_at is not None else 1
    state["free_remaining"] = remaining
    state["daily_limit"] = max(0, (remaining + spent) // days_left)


def _weir_can_spend(state: Mapping[str, Any], max_charge: int) -> bool:
    remaining = state.get("free_remaining")
    if not isinstance(remaining, int) or remaining < max_charge:
        return False
    spent = int(_weir_number(state, "spent"))
    daily_limit = int(_weir_number(state, "daily_limit"))
    return spent + max_charge <= daily_limit


def _weir_record_charge(
    state: dict[str, Any],
    response_headers: Mapping[str, str],
    posts: int,
    result_cost: int,
) -> None:
    charged: int | None = None
    raw = response_headers.get("x-credits-charged")
    if raw is not None:
        try:
            value = int(str(raw).strip())
        except ValueError:
            value = 0
        if value > 0:
            charged = value
    if charged is None:
        charged = 1 + posts * result_cost
    state["spent"] = int(_weir_number(state, "spent")) + charged
    remaining = state.get("free_remaining")
    if isinstance(remaining, int):
        state["free_remaining"] = max(0, remaining - charged)
    _save_weir_state(state)


def _iso_z(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _weir_x_items(posts: Any) -> list[Item]:
    items: list[Item] = []
    for post in posts or []:
        if not isinstance(post, dict):
            continue
        parts = [str(post.get("text") or "")]
        entities = post.get("entities") or {}
        if isinstance(entities, dict):
            for url_obj in entities.get("urls") or []:
                if isinstance(url_obj, dict):
                    parts.append(
                        str(
                            url_obj.get("expandedUrl")
                            or url_obj.get("expanded_url")
                            or url_obj.get("url")
                            or ""
                        )
                    )
                elif isinstance(url_obj, str):
                    parts.append(url_obj)
        items.append(
            Item(
                source="weir:x",
                text="\n".join(parts),
                ts=parse_iso(post.get("createdAt")),
                url=str(post.get("url") or ""),
                author=str(post.get("authorHandle") or post.get("handle") or ""),
            )
        )
    return items


def _weir_reddit_items(posts: Any) -> list[Item]:
    items: list[Item] = []
    for post in posts or []:
        if not isinstance(post, dict):
            continue
        parts = [
            str(post.get(k) or "")
            for k in ("title", "selftext", "urlOverriddenByDest", "url")
        ]
        permalink = str(post.get("permalink") or "")
        items.append(
            Item(
                source="weir:reddit",
                text="\n".join(parts),
                ts=parse_iso(post.get("createdAt")),
                url=f"https://www.reddit.com{permalink}" if permalink else str(post.get("url") or ""),
            )
        )
    return items


def _weir_search_x(
    headers: Mapping[str, str], state: dict[str, Any], now: float
) -> tuple[list[Item], bool]:
    earliest = now - WEIR_X_WINDOW_SECONDS
    previous = state.get("x_checkpoint")
    if not isinstance(previous, dict):
        previous = {}
    prev_since = parse_iso(previous.get("since"))
    prev_until = parse_iso(previous.get("until"))
    prev_cursor = previous.get("cursor")
    if (
        prev_cursor
        and prev_since is not None
        and prev_until is not None
        and prev_until >= earliest
    ):
        since_ts = prev_since
        until_ts = prev_until
        cursor: str | None = str(prev_cursor)
    else:
        completed = parse_iso(previous.get("completed_at"))
        since_ts = max(earliest, completed - WEIR_X_OVERLAP_SECONDS) if completed is not None else earliest
        until_ts = now
        cursor = None
    since = _iso_z(since_ts)
    until = _iso_z(until_ts)
    items: list[Item] = []
    answered = False
    max_charge = 1 + WEIR_X_LIMIT * WEIR_X_RESULT_COST
    for page in range(WEIR_MAX_PAGES):
        if not _weir_can_spend(state, max_charge):
            break
        body: dict[str, Any] = {
            "query": "url:claude.ai/referral -filter:nativeretweets",
            "since": since,
            "until": until,
            "sort": "latest",
            "limit": WEIR_X_LIMIT,
        }
        if cursor:
            body["cursor"] = cursor
        try:
            data, response_headers = _weir_http_json(
                WEIR_X_URL,
                headers=headers,
                state=state,
                now=now,
                method="POST",
                data=json.dumps(body).encode(),
                timeout=30,
            )
        except Exception as exc:  # noqa: BLE001 - keep pages already fetched
            if page == 0:
                raise
            logger.warning("weir: X search page %s failed: %s", page + 1, exc)
            break
        answered = True
        posts = data.get("data") if isinstance(data, dict) else None
        if not isinstance(posts, list):
            raise RuntimeError("weir: X search response missing posts")
        items.extend(_weir_x_items(posts))
        _weir_record_charge(state, response_headers, len(posts), WEIR_X_RESULT_COST)
        meta = data.get("meta") if isinstance(data, dict) else None
        next_cursor = meta.get("nextCursor") if isinstance(meta, dict) else None
        cursor = str(next_cursor) if next_cursor else None
        if cursor:
            state["x_checkpoint"] = {"since": since, "until": until, "cursor": cursor}
            _save_weir_state(state)
        else:
            break
    if answered:
        state["last_x_search"] = now
        if cursor:
            state["x_checkpoint"] = {"since": since, "until": until, "cursor": cursor}
        else:
            state["x_checkpoint"] = {"completed_at": until}
        _save_weir_state(state)
    return items, answered


def _weir_search_reddit(
    headers: Mapping[str, str], state: dict[str, Any], now: float
) -> list[Item]:
    body = {
        "query": 'url:claude.ai/referral OR "claude.ai/referral/"',
        "sort": "new",
        "time": "hour",
        "limit": WEIR_REDDIT_LIMIT,
    }
    data, response_headers = _weir_http_json(
        WEIR_REDDIT_URL,
        headers=headers,
        state=state,
        now=now,
        method="POST",
        data=json.dumps(body).encode(),
        timeout=30,
        scope="reddit",
    )
    posts = data.get("data") if isinstance(data, dict) else None
    if not isinstance(posts, list):
        raise RuntimeError("weir: Reddit search response missing posts")
    items = _weir_reddit_items(posts)
    _weir_record_charge(state, response_headers, len(posts), WEIR_REDDIT_RESULT_COST)
    return items


def fetch_weir(now: float, env: Mapping[str, str]) -> list[Item]:
    key = env.get("WEIR_API_KEY", "").strip()
    if not key:
        raise SkipSource("WEIR_API_KEY not set")
    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    state = _load_weir_state()
    if _weir_number(state, "cooldown_until") > now:
        return []
    x_due = now - _weir_number(state, "last_x_search") >= WEIR_X_GAP_SECONDS
    reddit_due = (
        now - _weir_number(state, "last_reddit_search") >= WEIR_REDDIT_GAP_SECONDS
        and _weir_number(state, "reddit_cooldown_until") <= now
    )
    if not x_due and not reddit_due:
        return []
    remaining, resets_raw = _weir_fetch_usage(headers, state, now)
    _weir_prepare_budget(state, remaining, resets_raw, now)
    _save_weir_state(state)
    items: list[Item] = []
    x_answered = False
    if x_due:
        if _weir_can_spend(state, 1 + WEIR_X_LIMIT * WEIR_X_RESULT_COST):
            x_items, x_answered = _weir_search_x(headers, state, now)
            items.extend(x_items)
        else:
            logger.info("weir: X search skipped (credit budget)")
    if reddit_due:
        if _weir_can_spend(state, 1 + WEIR_REDDIT_LIMIT * WEIR_REDDIT_RESULT_COST):
            try:
                items.extend(_weir_search_reddit(headers, state, now))
                state["last_reddit_search"] = now
                _save_weir_state(state)
            except Exception as exc:  # noqa: BLE001 - keep X results
                if not x_answered:
                    raise
                logger.warning("weir: Reddit search failed: %s", exc)
        else:
            logger.info("weir: Reddit search skipped (credit budget)")
    _save_weir_state(state)
    return items


# --------------------------------------------------------------------------- #
# 13. Reddit OAuth API (optional)
# --------------------------------------------------------------------------- #

def fetch_reddit_oauth(now: float, env: Mapping[str, str]) -> list[Item]:
    client_id = env.get("REDDIT_CLIENT_ID", "").strip()
    client_secret = env.get("REDDIT_CLIENT_SECRET", "").strip()
    if not (client_id and client_secret):
        raise SkipSource("REDDIT_CLIENT_ID / REDDIT_CLIENT_SECRET not set")
    ua = env.get("REDDIT_USER_AGENT", "").strip() or USER_AGENT
    basic = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
    token_body = urllib.parse.urlencode({"grant_type": "client_credentials"}).encode()
    token_data = get_json(
        "https://www.reddit.com/api/v1/access_token",
        method="POST",
        data=token_body,
        headers={
            "Authorization": f"Basic {basic}",
            "User-Agent": ua,
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        },
        timeout=20,
    )
    access = (token_data or {}).get("access_token")
    if not access:
        raise RuntimeError(f"reddit token error: {str(token_data)[:120]}")
    headers = {"Authorization": f"Bearer {access}", "User-Agent": ua, "Accept": "application/json"}
    items: list[Item] = []
    for query in ('"claude.ai/referral"', '"claude.ai/invite"'):
        params = {"q": query, "sort": "new", "limit": "100", "t": "hour"}
        data = get_json(
            f"https://oauth.reddit.com/search?{urllib.parse.urlencode(params)}",
            headers=headers,
            timeout=25,
        )
        children = ((data or {}).get("data") or {}).get("children") or []
        for child in children:
            row = child.get("data") or {}
            text = "\n".join(str(row.get(k) or "") for k in ("title", "selftext", "url", "body"))
            if not text.strip():
                continue
            permalink = str(row.get("permalink") or "")
            items.append(
                Item(
                    source="reddit_oauth",
                    text=text,
                    ts=float(row.get("created_utc") or 0) or None,
                    url=f"https://www.reddit.com{permalink}" if permalink else "",
                    author=str(row.get("author") or ""),
                )
            )
    return items


# --------------------------------------------------------------------------- #
# 14. SearXNG instances (optional; configured via SEARX_INSTANCES)
# --------------------------------------------------------------------------- #

def fetch_searx(now: float, env: Mapping[str, str]) -> list[Item]:
    raw = env.get("SEARX_INSTANCES", "").strip()
    if not raw:
        raise SkipSource("SEARX_INSTANCES not set")
    items: list[Item] = []
    errors: list[str] = []
    for base in [x.strip() for x in raw.split(",") if x.strip()]:
        params = {"q": '"claude.ai/referral"', "format": "json", "time_range": "day"}
        url = f"{base.rstrip('/')}/search?{urllib.parse.urlencode(params)}"
        try:
            data = get_json(url, timeout=20)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{base}: {exc}")
            continue
        host = urllib.parse.urlparse(base).netloc or base
        for result in (data or {}).get("results") or []:
            text = "\n".join(str(result.get(k) or "") for k in ("title", "url", "content"))
            if not text.strip():
                continue
            items.append(
                Item(
                    source=f"searx:{host}",
                    text=text,
                    ts=now,
                    url=str(result.get("url") or ""),
                )
            )
    if not items and errors:
        raise RuntimeError("; ".join(errors[:2]))
    return items


# --------------------------------------------------------------------------- #
# 15. Bing RSS web search
# --------------------------------------------------------------------------- #

BING_QUERIES = [
    '"claude.ai/referral"',
    '"claude.ai/referral" site:instagram.com',
    '"claude.ai/referral" site:x.com',
    '"claude.ai/referral" site:twitter.com',
    '"claude.ai/referral" site:threads.net',
    '"claude.ai/referral" site:tiktok.com',
    '"claude.ai/referral" site:facebook.com',
    '"claude.ai/referral/"',
    '"claude.ai/referral" guest pass',
    '"claude.ai/referral" claude code',
    "claude guest pass referral",
    "claude.ai referral free week",
    "site:t.me claude guest pass",
    'site:reddit.com "claude.ai/referral"',
    'site:medium.com "claude.ai/referral"',
    'site:github.com "claude.ai/referral"',
]
BING_FETCH_LIMIT = 5
_BING_FETCHED_URLS: set[str] = set()
_BING_FETCHED_MAX = 20000


def parse_bing_rss(xml_text: str) -> list[Item]:
    try:
        root = ET.fromstring(xml_text.strip())
    except ET.ParseError:
        return []
    items: list[Item] = []
    for el in root.iter():
        if _local(el.tag) != "item":
            continue
        title = ""
        description = ""
        link = ""
        date_text = ""
        for child in el:
            name = _local(child.tag)
            text = "".join(child.itertext())
            if name == "title":
                title = text
            elif name == "description":
                description = text
            elif name == "link":
                link = text.strip()
            elif name == "pubdate":
                date_text = text.strip()
        text = clean_text(f"{title}\n{description}").strip()
        if not text:
            continue
        items.append(Item(source="bing", text=text, ts=parse_date(date_text), url=link))
    return items


def _bing_fetch_url(link: str) -> str:
    match = re.match(r"https?://t\.me/([^/?#]+)/(\d+)", link)
    if match:
        return f"https://t.me/s/{match.group(1)}"
    return link


def _fetch_bing_page(link: str, now: float) -> Item | None:
    try:
        page = get_text(
            _bing_fetch_url(link),
            timeout=10,
            headers={"Accept": "text/html"},
            retries=0,
        )
    except Exception:  # noqa: BLE001 - page fetches are best-effort
        return None
    text = _code_snippet_text(page)
    if not text:
        return None
    return Item(source="bing", text=text, ts=now, url=link)


def fetch_bing(now: float, env: Mapping[str, str]) -> list[Item]:
    items: list[Item] = []
    errors: list[str] = []
    candidates: list[str] = []
    queued: set[str] = set()
    for query in BING_QUERIES:
        params = {"q": query, "format": "rss", "count": "50"}
        url = f"https://www.bing.com/search?{urllib.parse.urlencode(params)}"
        try:
            xml_text = get_text(url, timeout=20, headers={"Accept": "application/rss+xml"})
        except Exception as exc:  # noqa: BLE001
            errors.append(str(exc))
            continue
        parsed = parse_bing_rss(xml_text)
        items.extend(parsed)
        for item in parsed:
            link = item.url
            if (
                link.startswith(("http://", "https://"))
                and link not in _BING_FETCHED_URLS
                and link not in queued
            ):
                queued.add(link)
                candidates.append(link)
    if candidates:
        if len(_BING_FETCHED_URLS) > _BING_FETCHED_MAX:
            _BING_FETCHED_URLS.clear()
        selected = candidates[:BING_FETCH_LIMIT]
        _BING_FETCHED_URLS.update(selected)
        with ThreadPoolExecutor(max_workers=3) as pool:
            for page_item in pool.map(lambda link: _fetch_bing_page(link, now), selected):
                if page_item is not None:
                    items.append(page_item)
    if not items and errors:
        raise RuntimeError("; ".join(errors[:2]))
    return items


# --------------------------------------------------------------------------- #
# 16. YouTube search page
# --------------------------------------------------------------------------- #

YOUTUBE_SEARCH_URL = (
    "https://www.youtube.com/results?search_query=claude+pro+guest+pass+referral&sp=CAI%3D"
)
_YOUTUBE_REFERRAL_RE = re.compile(
    r"claude\.ai(?:\\?/|%2[fF])(?:referral|invite)(?:\\?/|%2[fF])[A-Za-z0-9_-]{6,64}",
    re.IGNORECASE,
)


def _youtube_text(value: Any) -> str:
    if not isinstance(value, dict):
        return ""
    simple = value.get("simpleText")
    if isinstance(simple, str):
        return simple
    runs = value.get("runs")
    if isinstance(runs, list):
        return "".join(str(run.get("text") or "") for run in runs if isinstance(run, dict))
    return ""


def _youtube_videos(value: Any, out: list[dict[str, Any]]) -> None:
    if isinstance(value, dict):
        video = value.get("videoRenderer")
        if isinstance(video, dict):
            out.append(video)
        for child in value.values():
            _youtube_videos(child, out)
    elif isinstance(value, list):
        for child in value:
            _youtube_videos(child, out)


def parse_youtube_page(page: str) -> list[Item]:
    items: list[Item] = []
    found_codes: set[str] = set()
    match = re.search(r"var\s+ytInitialData\s*=\s*(\{.*?\});\s*</script>", page, re.DOTALL)
    if match:
        try:
            data = json.loads(match.group(1))
        except ValueError:
            data = None
        videos: list[dict[str, Any]] = []
        if data is not None:
            _youtube_videos(data, videos)
        for video in videos:
            parts = [
                _youtube_text(video.get("title")),
                _youtube_text(video.get("descriptionSnippet")),
            ]
            for meta in video.get("detailedMetadataSnippets") or []:
                if isinstance(meta, dict):
                    parts.append(_youtube_text(meta.get("snippetText")))
            text = clean_text("\n".join(part for part in parts if part)).strip()
            codes = extract_codes(text)
            if not codes:
                continue
            found_codes.update(codes)
            video_id = str(video.get("videoId") or "")
            url = f"https://www.youtube.com/watch?v={video_id}" if video_id else YOUTUBE_SEARCH_URL
            items.append(Item(source="youtube", text=text, ts=None, url=url))
    for found in _YOUTUBE_REFERRAL_RE.finditer(page):
        codes = extract_codes(found.group(0))
        if not codes or all(code in found_codes for code in codes):
            continue
        found_codes.update(codes)
        start = max(0, found.start() - 300)
        end = min(len(page), found.end() + 300)
        snippet = " ".join(clean_text(page[start:end]).split())
        text = f"{snippet}\n{found.group(0)}".strip()
        items.append(Item(source="youtube", text=text, ts=None, url=YOUTUBE_SEARCH_URL))
    return items


def fetch_youtube(now: float, env: Mapping[str, str]) -> list[Item]:
    page = get_text(YOUTUBE_SEARCH_URL, timeout=25, headers={"Accept": "text/html"})
    return parse_youtube_page(page)


# --------------------------------------------------------------------------- #
# 17. Exa search API (optional; configured via EXA_API_KEYS)
# --------------------------------------------------------------------------- #

EXA_SEARCH_URL = "https://api.exa.ai/search"
EXA_DEFAULT_WINDOW_MINUTES = 180
_exa_key_index = 0


def _exa_keys(env: Mapping[str, str]) -> list[str]:
    raw = env.get("EXA_API_KEYS", "").strip() or env.get("EXA_API_KEY", "").strip()
    return [key.strip() for key in raw.split(",") if key.strip()]


def parse_exa_results(data: Any) -> list[Item]:
    items: list[Item] = []
    for result in (data or {}).get("results") or []:
        if not isinstance(result, dict):
            continue
        title = str(result.get("title") or "")
        text = str(result.get("text") or "")
        body = f"{title}\n{text}" if title else text
        if not body.strip():
            continue
        items.append(
            Item(
                source="exa",
                text=body,
                ts=parse_iso(result.get("publishedDate")),
                url=str(result.get("url") or ""),
            )
        )
    return items


def fetch_exa(now: float, env: Mapping[str, str]) -> list[Item]:
    global _exa_key_index
    keys = _exa_keys(env)
    if not keys:
        raise SkipSource("EXA_API_KEYS not set")
    window_raw = env.get("EXA_WINDOW_MINUTES", "").strip()
    try:
        window_minutes = float(window_raw) if window_raw else EXA_DEFAULT_WINDOW_MINUTES
    except ValueError:
        window_minutes = EXA_DEFAULT_WINDOW_MINUTES
    start = datetime.fromtimestamp(now - window_minutes * 60, tz=timezone.utc)
    payload = {
        "query": '"claude.ai/referral"',
        "numResults": 20,
        "type": "keyword",
        "startPublishedDate": start.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "contents": {"text": {"maxCharacters": 2000}},
    }
    body = json.dumps(payload).encode("utf-8")
    start_index = _exa_key_index % len(keys)
    last_error: Exception | None = None
    for offset in range(len(keys)):
        idx = (start_index + offset) % len(keys)
        try:
            data = get_json(
                EXA_SEARCH_URL,
                timeout=25,
                method="POST",
                data=body,
                headers={
                    "x-api-key": keys[idx],
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
                retries=0,
            )
        except urllib.error.HTTPError as exc:
            last_error = exc
            if exc.code in (429, 402):
                exc.close()
                continue
            raise
        _exa_key_index = (idx + 1) % len(keys)
        return parse_exa_results(data)
    assert last_error is not None
    raise RuntimeError(f"exa: all {len(keys)} keys failed: {last_error}")


# --------------------------------------------------------------------------- #
# 18. Discourse forums (search.json + latest.json + topic JSON)
# --------------------------------------------------------------------------- #

DISCOURSE_SITES = ["https://forum.referralcodes.com", "https://community.wappler.io"]
DISCOURSE_QUERIES = ["claude.ai/referral", "claude guest pass"]
DISCOURSE_SEARCH_PAGES = 2
DISCOURSE_TOPIC_LIMIT = 20
DISCOURSE_DELAY = 0.3
_DISCOURSE_TITLE_KEYWORDS = ("claude", "guest pass", "referral")


def _discourse_topic_item(base: str, host: str, topic_id: int, data: Any, now: float) -> Item | None:
    if not isinstance(data, dict):
        return None
    title = str(data.get("title") or "")
    posts = (data.get("post_stream") or {}).get("posts") or []
    parts = [title]
    for post in posts:
        if isinstance(post, dict):
            cooked = str(post.get("cooked") or "")
            if cooked:
                parts.append(cooked)
    text = _code_snippet_text("\n".join(parts))
    if not text:
        return None
    slug = str(data.get("slug") or "")
    url = f"{base}/t/{slug}/{topic_id}" if slug else f"{base}/t/{topic_id}"
    author = str(((data.get("details") or {}).get("created_by") or {}).get("username") or "")
    return Item(source=f"discourse:{host}", text=text, ts=now, url=url, author=author)


def fetch_discourse(now: float, env: Mapping[str, str]) -> list[Item]:
    items: list[Item] = []
    errors: list[str] = []
    for base in DISCOURSE_SITES:
        base = base.rstrip("/")
        host = urllib.parse.urlparse(base).netloc or base
        topic_ids: list[int] = []
        seen_ids: set[int] = set()
        for query in DISCOURSE_QUERIES:
            for page in range(1, DISCOURSE_SEARCH_PAGES + 1):
                url = f"{base}/search.json?{urllib.parse.urlencode({'q': query, 'page': page})}"
                try:
                    data = get_json(url, timeout=20)
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"{host}: {exc}")
                    break
                topics = (data or {}).get("topics") if isinstance(data, dict) else None
                if not topics:
                    break
                for topic in topics:
                    if not isinstance(topic, dict):
                        continue
                    tid = topic.get("id")
                    if isinstance(tid, int) and tid not in seen_ids:
                        seen_ids.add(tid)
                        topic_ids.append(tid)
                time.sleep(DISCOURSE_DELAY)
        try:
            latest = get_json(f"{base}/latest.json", timeout=20)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{host}: {exc}")
            latest = None
        if isinstance(latest, dict):
            for topic in latest.get("topics") or []:
                if not isinstance(topic, dict):
                    continue
                title = str(topic.get("title") or "").lower()
                if not any(keyword in title for keyword in _DISCOURSE_TITLE_KEYWORDS):
                    continue
                tid = topic.get("id")
                if isinstance(tid, int) and tid not in seen_ids:
                    seen_ids.add(tid)
                    topic_ids.append(tid)
        for tid in topic_ids[:DISCOURSE_TOPIC_LIMIT]:
            try:
                topic_data = get_json(f"{base}/t/{tid}.json", timeout=20)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{host}/t/{tid}: {exc}")
                continue
            item = _discourse_topic_item(base, host, tid, topic_data, now)
            if item is not None:
                items.append(item)
            time.sleep(DISCOURSE_DELAY)
    if not items and errors:
        raise RuntimeError("; ".join(errors[:2]))
    return items


# --------------------------------------------------------------------------- #
# 19. Static public pages with referral links
# --------------------------------------------------------------------------- #

STATIC_PAGES = [
    "https://tiehoy.com/invites/claude/",
    "https://klinch.app/en/blog/claude-code-free/",
    "https://bestreferrallinks.com/claude-referral-link",
    "https://community.wappler.io/t/free-claude-guest-passes-first-come-first-served-3-spots/65339.json",
    "https://forum.referralcodes.com/t/free-week-of-claude-pro-guest-pass-full-pro-incl-claude-code/5507.json",
]


def fetch_static_pages(now: float, env: Mapping[str, str]) -> list[Item]:
    pages = list(STATIC_PAGES)
    pages.extend(
        url.strip() for url in env.get("EXTRA_STATIC_PAGES", "").split(",") if url.strip()
    )
    items: list[Item] = []
    errors: list[str] = []
    for url in dict.fromkeys(pages):
        try:
            body = get_text(
                url,
                timeout=20,
                headers={"Accept": "text/html, application/json;q=0.9, */*;q=0.8"},
            )
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{url}: {exc}")
            continue
        text = _code_snippet_text(body)
        if not text:
            continue
        items.append(Item(source="static_pages", text=text, ts=now, url=url))
    if not items and errors:
        raise RuntimeError("; ".join(errors[:2]))
    return items


# --------------------------------------------------------------------------- #
# 19b. parrainage.co Claude referral listing
# --------------------------------------------------------------------------- #

PARRAINAGE_URL = "https://parrainage.co/site/claude"
PARRAINAGE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}
_PARRAINAGE_TAG_RE = re.compile(r"<[^>]*\bdata-copy\s*=[^>]*>", re.IGNORECASE)
_PARRAINAGE_ATTR_RE = re.compile(r"""([\w:-]+)\s*=\s*(?:"([^"]*)"|'([^']*)')""")


def _parrainage_data_copy_values(page: str) -> list[tuple[str, str]]:
    values: list[tuple[str, str]] = []
    for tag in _PARRAINAGE_TAG_RE.findall(page):
        attrs: dict[str, str] = {}
        for match in _PARRAINAGE_ATTR_RE.finditer(tag):
            value = match.group(2) if match.group(2) is not None else match.group(3)
            attrs[match.group(1).lower()] = html.unescape(value or "")
        copy = attrs.get("data-copy", "").strip()
        if copy:
            values.append((attrs.get("data-copy-type", "").strip().lower(), copy))
    return values


def parse_parrainage_page(page: str, now: float) -> list[Item]:
    text = _page_text(page)
    extra: list[str] = []
    for kind, value in _parrainage_data_copy_values(page):
        if kind == "lien":
            extra.append(value)
        # Bare Claude referral codes are 10 characters; shorter codes are other programs.
        elif kind == "code" and len(value) == 10 and is_plausible_code(value, strict=True):
            extra.append(f"https://claude.ai/referral/{value}")
    if extra:
        text = text + "\n" + "\n".join(extra)
    codes = extract_codes(text, strict=True)
    if not codes:
        return []
    snippet = _code_snippet_text(text)
    present = set(extract_codes(snippet, strict=True))
    missing = [f"https://claude.ai/referral/{code}" for code in codes if code not in present]
    if missing:
        snippet = "\n".join(part for part in (snippet, *missing) if part)
    return [Item(source="parrainage", text=snippet, ts=now, url=PARRAINAGE_URL, strict=True)]


def fetch_parrainage(now: float, env: Mapping[str, str]) -> list[Item]:
    page = get_text(PARRAINAGE_URL, timeout=25, headers=PARRAINAGE_HEADERS)
    return parse_parrainage_page(page, now)


# --------------------------------------------------------------------------- #
# 20. Webz.io news + forums search API (optional; configured via WEBZ_API_TOKEN)
# --------------------------------------------------------------------------- #

WEBZ_API_BASE = "https://api.webz.io/api"
WEBZ_QUERY = '"claude.ai/referral"'
WEBZ_ENDPOINTS = (("news", "webz:news"), ("forums", "webz:forums"))
WEBZ_PAGE_SIZE = 10


def _webz_url(endpoint: str) -> str:
    params = urllib.parse.urlencode(
        {
            "q": WEBZ_QUERY,
            "size": WEBZ_PAGE_SIZE,
            "sort": "published",
            "order": "desc",
        }
    )
    return f"{WEBZ_API_BASE}/{endpoint}?{params}"


def parse_webz_posts(data: Any, source: str, now: float) -> list[Item]:
    items: list[Item] = []
    for post in (data or {}).get("posts") or []:
        if not isinstance(post, dict):
            continue
        title = str(post.get("title") or "")
        text = str(post.get("text") or "")
        url = str(post.get("url") or "")
        combined = "\n".join(part for part in (title, text, url) if part)
        snippet = _code_snippet_text(combined) if combined else ""
        if not snippet:
            continue
        items.append(
            Item(
                source=source,
                text=snippet,
                ts=now,
                url=url,
                author=str(post.get("author") or ""),
            )
        )
    return items


def _webz_error(endpoint: str, exc: Exception, token: str) -> str:
    if isinstance(exc, urllib.error.HTTPError):
        message = f"{endpoint}: HTTP {exc.code}"
        try:
            detail = exc.read().decode("utf-8", "replace").strip()
        except Exception:  # noqa: BLE001 - error body is best effort
            detail = ""
        finally:
            try:
                exc.close()
            except Exception:  # noqa: BLE001
                pass
        if detail:
            message = f"{message} {detail[:160]}"
    else:
        message = f"{endpoint}: {type(exc).__name__}: {exc}"
    return message.replace(token, "***")


def fetch_webz(now: float, env: Mapping[str, str]) -> list[Item]:
    token = env.get("WEBZ_API_TOKEN", "").strip()
    if not token:
        raise SkipSource("WEBZ_API_TOKEN not set")
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }
    items: list[Item] = []
    errors: list[str] = []
    for endpoint, source in WEBZ_ENDPOINTS:
        try:
            data = get_json(
                _webz_url(endpoint),
                timeout=30,
                headers=headers,
                retries=0,
            )
        except Exception as exc:  # noqa: BLE001 - keep the other endpoint's items
            errors.append(_webz_error(endpoint, exc, token))
            continue
        items.extend(parse_webz_posts(data, source, now))
    if not items and errors:
        raise RuntimeError("; ".join(errors[:2]))
    return items


# --------------------------------------------------------------------------- #
# 21. Treg API gateway (optional; configured via TREG_API_TOKEN)
# --------------------------------------------------------------------------- #

# Free-tier limits (treg.to/free FAQ): 350 free calls/day per team (~10,500 per
# 30 days), 50/hour across all tools, web tools 30/day per endpoint, social
# tools 200/day shared. Daily limits reset 00:00 UTC. Free calls stop at their
# limit and never become paid calls. Four calls per run every 3600s is 24
# runs/day: 24 web-search (limit 30), 72 social (limit 200), 96 total (~4/hour
# vs 50/hour, 96 vs 350/day).
TREG_API_BASE = "https://treg.to/call"
TREG_QUERY = '"claude.ai/referral"'
TREG_TIMEOUT = 30
TREG_ENDPOINTS: tuple[tuple[str, str, str, str], ...] = (
    ("treg:web", "treg.web.search:free", "results", "POST"),
    ("treg:x", "treg.x.search.posts:free", "posts", "POST"),
    ("treg:reddit", "treg.reddit.search.posts:free", "posts", "POST"),
    ("treg:threads", "scrapecreators.v1-threads-search:free", "posts", "GET"),
)
_TREG_TITLE_KEYS = ("title", "name", "headline")
_TREG_TEXT_KEYS = (
    "snippet",
    "description",
    "content",
    "text",
    "full_text",
    "caption",
    "summary",
    "excerpt",
    "excerpts",
    "body",
    "selftext",
    "highlights",
    "note",
    "entities",
    "urls",
)
_TREG_URL_KEYS = ("url", "link", "permalink", "href", "source_url", "post_url", "tweet_url")
_TREG_AUTHOR_KEYS = (
    "author",
    "author_name",
    "authorName",
    "authorUsername",
    "username",
    "screen_name",
    "handle",
    "user",
)


def _treg_value_text(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        return "\n".join(part for part in (_treg_value_text(v) for v in value) if part)
    if isinstance(value, dict):
        parts = []
        for key in (
            "text",
            "title",
            "snippet",
            "description",
            "content",
            "url",
            "link",
            "expanded_url",
            "unwound_url",
            "name",
        ):
            if key in value:
                part = _treg_value_text(value[key])
                if part:
                    parts.append(part)
        if parts:
            return "\n".join(parts)
        return "\n".join(
            part for part in (_treg_value_text(v) for v in value.values() if isinstance(v, str)) if part
        )
    return ""


def _treg_row_url(row: Any) -> str:
    if not isinstance(row, dict):
        return ""
    for key in _TREG_URL_KEYS:
        value = row.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    user = row.get("user")
    if isinstance(user, dict):
        username = user.get("username")
        code = row.get("code")
        if isinstance(username, str) and username.strip() and isinstance(code, str) and code.strip():
            return f"https://www.threads.net/@{username.strip()}/post/{code.strip()}"
    return ""


def _treg_row_author(row: Any) -> str:
    if not isinstance(row, dict):
        return ""
    for key in _TREG_AUTHOR_KEYS:
        value = row.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, dict):
            for sub in ("username", "screen_name", "name", "handle"):
                subval = value.get(sub)
                if isinstance(subval, str) and subval.strip():
                    return subval.strip()
    return ""


def _treg_row_text(row: Any) -> str:
    if isinstance(row, str):
        return row.strip()
    if not isinstance(row, dict):
        return ""
    parts: list[str] = []
    for keys in (_TREG_TITLE_KEYS, _TREG_TEXT_KEYS, _TREG_URL_KEYS):
        for key in keys:
            if key in row:
                value = _treg_value_text(row[key])
                if value:
                    parts.append(value)
    url = _treg_row_url(row)
    if url and url not in parts:
        parts.append(url)
    combined = "\n".join(parts)
    if extract_codes(combined):
        return combined
    try:
        return json.dumps(row, ensure_ascii=False)
    except (TypeError, ValueError):
        return combined


def _treg_rows(data: Any, field: str) -> list[Any]:
    if isinstance(data, list):
        return data
    if not isinstance(data, dict):
        return []
    candidates: list[Any] = []
    for wrapper in ("output", "data", "raw"):
        inner = data.get(wrapper)
        if isinstance(inner, (dict, list)):
            candidates.append(inner)
    candidates.append(data)
    keys = (field, "results", "posts", "rows", "items", "edges", "tweets", "articles", "data")
    for obj in candidates:
        if isinstance(obj, list):
            if obj and isinstance(obj[0], dict):
                return obj
            continue
        if not isinstance(obj, dict):
            continue
        for key in keys:
            rows = obj.get(key)
            if isinstance(rows, list):
                return rows
    return []


def _treg_items(rows: list[Any], source: str, now: float) -> list[Item]:
    items: list[Item] = []
    for row in rows:
        text = _treg_row_text(row)
        if not text:
            continue
        snippet = _code_snippet_text(text)
        if not snippet:
            continue
        items.append(
            Item(
                source=source,
                text=snippet,
                ts=now,
                url=_treg_row_url(row),
                author=_treg_row_author(row),
            )
        )
    return items


def _treg_body_error(data: Any) -> str:
    if not isinstance(data, dict):
        return ""
    detail = data.get("detail")
    if isinstance(detail, dict):
        error = detail.get("error")
        message = detail.get("message")
        if error or message:
            return " ".join(str(part) for part in (error, message) if part)
    if isinstance(detail, str) and detail.strip():
        return detail.strip()
    for key in ("error", "message"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, dict) and value:
            return json.dumps(value, ensure_ascii=False)[:200]
    if data.get("success") is False:
        return "success=false"
    meta = data.get("_treg")
    if isinstance(meta, dict):
        message = meta.get("message")
        if isinstance(message, str) and message.strip():
            return message.strip()
        if meta.get("outcome") == "error":
            return "treg outcome error"
    return ""


def _treg_error(endpoint: str, exc: Exception, token: str) -> str:
    if isinstance(exc, urllib.error.HTTPError):
        message = f"{endpoint}: HTTP {exc.code}"
        detail = ""
        try:
            raw = exc.read()
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8", "replace")
            if raw:
                raw = str(raw).strip()
                try:
                    payload = json.loads(raw)
                except ValueError:
                    payload = None
                if isinstance(payload, dict):
                    info = payload.get("detail") if isinstance(payload.get("detail"), dict) else payload
                    parts = [
                        str(info.get("error") or ""),
                        str(info.get("message") or payload.get("message") or ""),
                    ]
                    detail = " ".join(part for part in parts if part) or raw
                else:
                    detail = raw
        except Exception:  # noqa: BLE001 - error body is best effort
            detail = ""
        finally:
            try:
                exc.close()
            except Exception:  # noqa: BLE001
                pass
        if detail:
            message = f"{message} {detail[:200]}"
        headers = getattr(exc, "headers", None)
        if headers is not None and hasattr(headers, "get"):
            retry_after = headers.get("Retry-After")
            if retry_after:
                message = f"{message} (retry-after {retry_after})"
    else:
        message = f"{endpoint}: {type(exc).__name__}: {exc}"
    return message.replace(token, "***")


def fetch_treg(now: float, env: Mapping[str, str]) -> list[Item]:
    token = env.get("TREG_API_TOKEN", "").strip()
    if not token:
        raise SkipSource("TREG_API_TOKEN not set")
    base_headers = {
        "X-Treg-Token": token,
        "Accept": "application/json",
    }
    items: list[Item] = []
    errors: list[str] = []
    for source, tool_id, field, method in TREG_ENDPOINTS:
        url = f"{TREG_API_BASE}/{tool_id}"
        headers = dict(base_headers)
        kwargs: dict[str, Any] = {
            "timeout": TREG_TIMEOUT,
            "headers": headers,
            "retries": 0,
        }
        if method == "GET":
            url = f"{url}?{urllib.parse.urlencode({'query': TREG_QUERY})}"
        else:
            kwargs["method"] = "POST"
            kwargs["data"] = json.dumps({"q": TREG_QUERY}).encode("utf-8")
            headers["Content-Type"] = "application/json"
        try:
            data = get_json(url, **kwargs)
        except Exception as exc:  # noqa: BLE001 - keep the other endpoints' items
            errors.append(_treg_error(source, exc, token))
            continue
        rows = _treg_rows(data, field)
        items.extend(_treg_items(rows, source, now))
        if not rows:
            detail = _treg_body_error(data)
            if detail:
                errors.append(f"{source}: {detail}".replace(token, "***"))
    if not items and errors:
        raise RuntimeError("; ".join(errors[:2]))
    return items


# --------------------------------------------------------------------------- #
# Registry: (name, fetcher, max_age_minutes override or None)
# --------------------------------------------------------------------------- #

SourceFn = Callable[[float, Mapping[str, str]], list[Item]]

SOURCES: list[tuple[str, SourceFn, float | None]] = [
    ("directory", fetch_directory, None),
    ("reddit_arctic", fetch_reddit_arctic, None),
    ("hackernews", fetch_hackernews, None),
    ("github", fetch_github, None),
    ("github_code", fetch_github_code, None),
    ("bluesky", fetch_bluesky, None),
    ("mastodon", fetch_mastodon, None),
    ("lemmy", fetch_lemmy, None),
    ("lobsters", fetch_lobsters, None),
    ("fourchan", fetch_fourchan, None),
    ("telegram", fetch_telegram, None),
    ("telegram_embed", fetch_telegram_embed, None),
    ("rss", fetch_rss, None),
    ("news_rss", fetch_news_rss, None),
    ("weir", fetch_weir, None),
    ("reddit_oauth", fetch_reddit_oauth, None),
    ("searx", fetch_searx, None),
    ("bing", fetch_bing, None),
    ("discourse", fetch_discourse, None),
    ("static_pages", fetch_static_pages, None),
    ("parrainage", fetch_parrainage, None),
    ("youtube", fetch_youtube, None),
    ("exa", fetch_exa, None),
    ("webz", fetch_webz, None),
    ("treg", fetch_treg, None),
]
