# -*- coding: utf-8 -*-
"""輕量級串流中繼資料擷取模組（僅解析 HLS/m3u8 等串流資訊，不執行本機下載）。"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from typing import Any

from core.http_client import default_log_info, normalize_input_url
from parsers import get_media_items

LogCallback = Callable[[str], None]


@dataclass
class MediaMetadata:
    """標準化媒體串流中繼資料結構。"""

    title: str
    m3u8_url: str
    headers: dict[str, str] = field(default_factory=dict)
    ext: str = "mp4"
    source_url: str = ""
    media_type: str = "hls"
    backup_urls: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """轉換為可序列化字典。"""
        return asdict(self)

    def to_json(self, indent: int | None = None) -> str:
        """序列化為 JSON 字串。"""
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent)


def _sanitize_headers(raw_headers: Any) -> dict[str, str]:
    """清理並正規化 HTTP Headers 字典，移除空值與 None。"""
    if not isinstance(raw_headers, Mapping):
        return {}

    cleaned: dict[str, str] = {}
    for key, value in raw_headers.items():
        if key is None or value is None:
            continue
        key_str = str(key).strip()
        value_str = str(value).strip()
        if key_str and value_str:
            cleaned[key_str] = value_str
    return cleaned


def _normalize_item(item: Mapping[str, Any], source_url: str) -> MediaMetadata:
    """將解析器回傳的項目字典正規化為 MediaMetadata。"""
    title = str(item.get("title") or "video").strip() or "video"
    m3u8_url = str(item.get("url") or "").strip()
    headers = _sanitize_headers(item.get("headers") or {})
    ext = str(item.get("ext") or "mp4")
    webpage_url = str(item.get("webpage_url") or source_url)
    media_type = str(item.get("type") or "hls")
    backup_urls = [str(u) for u in (item.get("backup_urls") or []) if u]

    return MediaMetadata(
        title=title,
        m3u8_url=m3u8_url,
        headers=headers,
        ext=ext,
        source_url=webpage_url,
        media_type=media_type,
        backup_urls=backup_urls,
    )


def _is_m3u8_item(meta: MediaMetadata) -> bool:
    """判斷中繼資料是否屬於 m3u8 / HLS 串流。"""
    return "m3u8" in meta.m3u8_url.lower() or meta.media_type == "hls"


def extract_m3u8_metadata(
    url: str,
    cookies: Any = None,
    pref_quality: str = "auto",
    yt_auth_mode: str = "auto",
    yt_cookie: str = "",
    only_m3u8: bool = True,
    log_cb: LogCallback | None = None,
) -> list[MediaMetadata]:
    """擷取單一網址的串流中繼資料，不觸發任何本機影片或 ffmpeg 下載。"""
    normalized_url = normalize_input_url(url)
    if not normalized_url:
        return []

    raw_items = (
        get_media_items(
            normalized_url,
            cookies=cookies,
            pref_quality=pref_quality,
            yt_auth_mode=yt_auth_mode,
            yt_cookie=yt_cookie,
            log_cb=log_cb,
        )
        or []
    )

    results: list[MediaMetadata] = []
    for item in raw_items:
        if not isinstance(item, Mapping):
            continue
        meta = _normalize_item(item, normalized_url)
        if only_m3u8 and not _is_m3u8_item(meta):
            continue
        results.append(meta)
    return results


def extract_batch_metadata(
    urls: Sequence[str],
    cookies: Any = None,
    pref_quality: str = "auto",
    yt_auth_mode: str = "auto",
    yt_cookie: str = "",
    only_m3u8: bool = True,
    skip_errors: bool = True,
    log_cb: LogCallback | None = None,
) -> list[MediaMetadata]:
    """批次擷取多個網址的串流中繼資料（自動略過空白行與 # 註解行）。"""
    log = log_cb if callable(log_cb) else default_log_info
    collected: list[MediaMetadata] = []

    for raw_url in urls:
        line = (raw_url or "").strip()
        if not line or line.startswith("#"):
            continue
        try:
            items = extract_m3u8_metadata(
                line,
                cookies=cookies,
                pref_quality=pref_quality,
                yt_auth_mode=yt_auth_mode,
                yt_cookie=yt_cookie,
                only_m3u8=only_m3u8,
                log_cb=log_cb,
            )
            collected.extend(items)
        except Exception as exc:
            if not skip_errors:
                raise
            log(f"⚠️ 略過解析失敗網址 ({line}): {exc}")

    return collected


def dump_metadata_json(items: Sequence[MediaMetadata], indent: int = 2) -> str:
    """將多筆 MediaMetadata 序列化為格式化的 JSON 字串。"""
    return json.dumps([item.to_dict() for item in items], ensure_ascii=False, indent=indent)
