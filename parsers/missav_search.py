# -*- coding: utf-8 -*-
"""MissAV 搜尋結果爬蟲與網址過濾工具。"""

from __future__ import annotations

import html as html_lib
import re
from typing import Callable
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit, urlunsplit

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,"
        "image/avif,image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7"
    ),
    "Accept-Language": "zh-TW,zh;q=0.9,en-US;q=0.8,en;q=0.7",
    "Sec-Ch-Ua": '"Chromium";v="124", "Google Chrome";v="124", "Not-A.Brand";v="99"',
    "Sec-Ch-Ua-Mobile": "?0",
    "Sec-Ch-Ua-Platform": '"macOS"',
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
}

IMPERSONATES = ["chrome124", "chrome120", "chrome110", "safari15_5"]

_EXCLUDED_PATH_SEGMENTS = {
    "search",
    "genres",
    "genre",
    "actresses",
    "actress",
    "makers",
    "maker",
    "series",
    "labels",
    "label",
    "tags",
    "tag",
    "dmca",
    "terms",
    "privacy",
    "login",
    "register",
    "signup",
    "vip",
    "site",
    "playlists",
    "playlist",
    "articles",
    "article",
    "contact",
    "about",
    "faq",
    "help",
    "channels",
    "channel",
    "directors",
    "director",
    "cdn-cgi",
    "api",
    "assets",
    "static",
    "images",
    "img",
    "css",
    "js",
    "user",
    "users",
    "account",
    "profile",
    "history",
    "favorites",
    "watch-later",
    "comments",
    "report",
    "ads",
    "promo",
    "random",
    "popular",
    "top",
    "new",
    "release",
    "releases",
    "today-hot",
    "weekly-hot",
    "monthly-hot",
    "uncensored",
    "uncensored-leak",
    "chinese-subtitle",
    "english-subtitle",
}

_ASSET_EXTENSIONS = (
    ".jpg",
    ".jpeg",
    ".png",
    ".webp",
    ".gif",
    ".svg",
    ".ico",
    ".css",
    ".js",
    ".json",
    ".xml",
    ".pdf",
    ".zip",
    ".mp4",
    ".m3u8",
    ".ts",
    ".php",
    ".html",
    ".htm",
)

_NOISE_CONTAINER_PATTERN = re.compile(
    r"<(script|style|noscript|header|nav|footer|aside)\b[^>]*>.*?</\1\s*>",
    re.IGNORECASE | re.DOTALL,
)
_DIV_TAG_PATTERN = re.compile(r"<(/?)div\b([^>]*)>", re.IGNORECASE)
_CLASS_ATTR_PATTERN = re.compile(r'\bclass\s*=\s*(["\'])(.*?)\1', re.IGNORECASE | re.DOTALL)
_ID_ATTR_PATTERN = re.compile(r'\bid\s*=\s*(["\'])(.*?)\1', re.IGNORECASE | re.DOTALL)
_ANCHOR_TAG_PATTERN = re.compile(r"<a\b([^>]*)>(.*?)</a>", re.IGNORECASE | re.DOTALL)
_HREF_ATTR_PATTERN = re.compile(r'\bhref\s*=\s*(["\'])(.*?)\1', re.IGNORECASE | re.DOTALL)
_REL_NEXT_OR_PREV_PATTERN = re.compile(
    r'\brel\s*=\s*(["\']?)[^"\'>]*\b(?:next|prev)\b', re.IGNORECASE
)
_SLUG_PATTERN = re.compile(r"^[a-z0-9]+(?:[-_][a-z0-9]+)*$")
_NON_VIDEO_CODE_PATTERN = re.compile(r"^(?:dm|page|p)-?\d+$")


def fetch_missav_search_html(url: str) -> str:
    """使用 curl_cffi 模擬瀏覽器指紋抓取 MissAV 搜尋頁 HTML。"""
    from curl_cffi import requests as curl_requests

    last_err = None
    for imp in IMPERSONATES:
        try:
            res = curl_requests.get(
                url,
                headers=DEFAULT_HEADERS,
                impersonate=imp,
                timeout=15,
            )
            if res.status_code == 200:
                return res.text
            last_err = f"HTTP Error {res.status_code}"
        except Exception as e:
            last_err = str(e)

    raise ValueError(f"MissAV 搜尋頁抓取失敗: HTTP 請求失敗 ({last_err})")


def build_search_page_url(search_url: str, page: int) -> str:
    """設定或更新搜尋網址的 page query parameter，保留其餘參數（如 sort=views）。"""
    parsed = urlsplit(search_url)
    query_dict = parse_qs(parsed.query, keep_blank_values=True)
    target_page = 1 if page <= 1 else int(page)
    query_dict["page"] = [str(target_page)]
    new_query = urlencode(query_dict, doseq=True)
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, new_query, parsed.fragment))


def _scan_div_blocks(
    html_text: str,
    predicate: Callable[[str, str], bool],
) -> list[tuple[int, int]]:
    """找出頂層符合 predicate(class_val, id_val) 的平衡 <div> 區間。"""
    ranges: list[tuple[int, int]] = []
    stack: list[tuple[int, bool]] = []
    inside_matched = False

    for match in _DIV_TAG_PATTERN.finditer(html_text):
        is_closing = bool(match.group(1))
        attrs = match.group(2)

        if not is_closing:
            if attrs.rstrip().endswith("/"):
                continue
            matched_here = False
            if not inside_matched:
                cls_match = _CLASS_ATTR_PATTERN.search(attrs)
                id_match = _ID_ATTR_PATTERN.search(attrs)
                cls_val = cls_match.group(2) if cls_match else ""
                id_val = id_match.group(2) if id_match else ""
                if predicate(cls_val, id_val):
                    matched_here = True
                    inside_matched = True
            stack.append((match.start(), matched_here))
        else:
            if not stack:
                continue
            start_pos, was_matched = stack.pop()
            if was_matched:
                ranges.append((start_pos, match.end()))
                inside_matched = False

    while stack:
        start_pos, was_matched = stack.pop()
        if was_matched:
            ranges.append((start_pos, len(html_text)))

    ranges.sort(key=lambda item: item[0])
    return ranges


def _strip_div_blocks(
    html_text: str,
    predicate: Callable[[str, str], bool],
) -> str:
    """移除所有符合 predicate(class_val, id_val) 的 <div> 區塊。"""
    ranges = _scan_div_blocks(html_text, predicate)
    if not ranges:
        return html_text
    parts: list[str] = []
    cursor = 0
    for start, end in ranges:
        if start > cursor:
            parts.append(html_text[cursor:start])
        cursor = max(cursor, end)
    if cursor < len(html_text):
        parts.append(html_text[cursor:])
    return "".join(parts)


def _extract_div_blocks(
    html_text: str,
    predicate: Callable[[str, str], bool],
) -> list[str]:
    """擷取所有頂層符合 predicate(class_val, id_val) 的 <div> 區塊內容。"""
    ranges = _scan_div_blocks(html_text, predicate)
    return [html_text[start:end] for start, end in ranges]


def _is_noise_div(cls_val: str, id_val: str) -> bool:
    combined = f"{cls_val} {id_val}"
    return bool(
        re.search(
            r"\b(?:sidebar|pagination|pager|breadcrumbs?|breadcrumb)\b",
            combined,
            re.IGNORECASE,
        )
    )


def _is_same_or_missav_host(candidate_netloc: str, base_netloc: str) -> bool:
    cand = candidate_netloc.lower().removeprefix("www.")
    base = base_netloc.lower().removeprefix("www.")
    if not cand or not base:
        return False
    if cand == base:
        return True
    if cand.startswith("missav.") and base.startswith("missav."):
        return True
    return False


def _is_video_slug(slug: str) -> bool:
    if not slug or slug.endswith(_ASSET_EXTENSIONS):
        return False
    if slug in _EXCLUDED_PATH_SEGMENTS:
        return False
    if _NON_VIDEO_CODE_PATTERN.match(slug):
        return False
    if not _SLUG_PATTERN.match(slug):
        return False
    if not re.search(r"\d", slug):
        return False
    if re.search(r"[a-z]", slug):
        return True
    return bool(re.match(r"^\d{4,}[-_]\d+$", slug))


def _normalize_video_url(raw_href: str, base_url: str) -> str | None:
    href = html_lib.unescape(raw_href).strip()
    if not href or href.startswith(("#", "javascript:", "mailto:", "tel:", "data:")):
        return None

    joined = urljoin(base_url, href)
    parsed = urlsplit(joined)
    if parsed.scheme not in ("http", "https"):
        return None

    base_parsed = urlsplit(base_url)
    if not _is_same_or_missav_host(parsed.netloc, base_parsed.netloc):
        return None

    query_params = parse_qs(parsed.query, keep_blank_values=True)
    if "page" in query_params:
        return None

    clean_path = parsed.path.rstrip("/")
    if not clean_path:
        return None

    segments = [seg for seg in clean_path.split("/") if seg]
    if not segments or len(segments) > 4:
        return None

    lower_segments = [seg.lower() for seg in segments]
    if any(seg in _EXCLUDED_PATH_SEGMENTS for seg in lower_segments):
        return None

    if not _is_video_slug(lower_segments[-1]):
        return None

    return urlunsplit((parsed.scheme, parsed.netloc, clean_path, "", ""))


def extract_video_urls_from_search_html(
    html: str,
    base_url: str = "https://missav.ai",
) -> list[str]:
    """從 MissAV 搜尋結果頁 HTML 擷取主列表影片網址並保序去重。"""
    if not html:
        return []

    cleaned_html = _NOISE_CONTAINER_PATTERN.sub(" ", html)
    cleaned_html = _strip_div_blocks(cleaned_html, _is_noise_div)

    grid_blocks = _extract_div_blocks(
        cleaned_html,
        lambda cls, _id: bool(re.search(r"\bgrid\b", cls, re.IGNORECASE)),
    )
    if grid_blocks:
        target_chunks = grid_blocks
    else:
        thumb_blocks = _extract_div_blocks(
            cleaned_html,
            lambda cls, _id: bool(re.search(r"\bthumbnail\b", cls, re.IGNORECASE)),
        )
        target_chunks = thumb_blocks if thumb_blocks else [cleaned_html]

    extracted: list[str] = []
    for chunk in target_chunks:
        for anchor_match in _ANCHOR_TAG_PATTERN.finditer(chunk):
            attrs = anchor_match.group(1)
            if _REL_NEXT_OR_PREV_PATTERN.search(attrs):
                continue
            href_match = _HREF_ATTR_PATTERN.search(attrs)
            if not href_match:
                continue
            normalized = _normalize_video_url(href_match.group(2), base_url)
            if normalized:
                extracted.append(normalized)

    return list(dict.fromkeys(extracted))


def has_next_search_page(html: str, current_page: int) -> bool:
    """檢查 HTML 分頁區塊是否存在下一頁連結。"""
    if not html:
        return False

    next_page = int(current_page) + 1

    if re.search(r"<link\b[^>]*\brel\s*=\s*[\"']?next\b", html, re.IGNORECASE):
        return True

    next_page_query_re = re.compile(rf"(?:[?&]page={next_page})(?:[&#\"'\s]|$)")

    for anchor_match in _ANCHOR_TAG_PATTERN.finditer(html):
        attrs = anchor_match.group(1)
        inner_html = anchor_match.group(2)

        if re.search(
            r'aria-disabled\s*=\s*["\']true["\']|\bdisabled\b|\bcursor-not-allowed\b',
            attrs,
            re.IGNORECASE,
        ):
            continue

        if re.search(r'\brel\s*=\s*["\']?next\b', attrs, re.IGNORECASE):
            return True

        href_match = _HREF_ATTR_PATTERN.search(attrs)
        if href_match:
            href_val = html_lib.unescape(href_match.group(2))
            if next_page_query_re.search(href_val):
                return True

        aria_match = re.search(
            r'aria-label\s*=\s*(["\'])(.*?)\1',
            attrs,
            re.IGNORECASE | re.DOTALL,
        )
        if aria_match:
            aria_val = html_lib.unescape(aria_match.group(2)).strip().lower()
            if "next" in aria_val or "下一頁" in aria_val or "下一页" in aria_val:
                return True

        text = html_lib.unescape(re.sub(r"<[^>]+>", "", inner_html)).strip().lower()
        if text in {"next", "next »", "next ›", "下一頁", "下一页"}:
            return True

    return False


def filter_missav_urls(
    urls: list[str],
    only_uncensored_leak: bool = False,
) -> list[str]:
    """依是否只保留無碼流出 (uncensored-leak) 過濾影片網址並保序去重。"""
    deduped = list(dict.fromkeys(urls))
    if not only_uncensored_leak:
        return deduped

    return [
        url
        for url in deduped
        if urlsplit(url).path.rstrip("/").lower().endswith("uncensored-leak")
    ]


def chunk_urls(urls: list[str], size: int = 15) -> list[list[str]]:
    """將網址串列依固定大小切分為多個子串列。"""
    if size <= 0:
        raise ValueError("size 必須為正整數")
    if not urls:
        return []
    return [urls[i : i + size] for i in range(0, len(urls), size)]


def scrape_missav_search_urls(
    search_url: str,
    max_pages: int = 5,
    only_uncensored_leak: bool = False,
    fetcher: Callable[[str], str] | None = None,
) -> dict:
    """跨頁抓取 MissAV 搜尋結果影片網址並彙整過濾結果。"""
    fetch_fn = fetcher if fetcher is not None else fetch_missav_search_html

    parsed = urlsplit(search_url)
    base_url = (
        f"{parsed.scheme}://{parsed.netloc}"
        if parsed.scheme and parsed.netloc
        else "https://missav.ai"
    )

    all_urls: list[str] = []
    seen: set[str] = set()
    pages_fetched = 0

    for page in range(1, max(0, int(max_pages)) + 1):
        page_url = build_search_page_url(search_url, page)
        html = fetch_fn(page_url)
        pages_fetched += 1

        page_urls = extract_video_urls_from_search_html(html, base_url=base_url)
        new_urls = [u for u in page_urls if u not in seen]
        if not new_urls:
            break

        for u in new_urls:
            seen.add(u)
            all_urls.append(u)

        if not has_next_search_page(html, page):
            break

    return {
        "all_urls": all_urls,
        "filtered_urls": filter_missav_urls(
            all_urls,
            only_uncensored_leak=only_uncensored_leak,
        ),
        "pages_fetched": pages_fetched,
    }
