# -*- coding: utf-8 -*-
"""共用網路限速模組：提供 Mbps 換算、執行緒安全 Token Bucket 節流器與 config.json 讀取。"""

import json
import os
import threading
import time

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_FILE = os.path.join(BASE_DIR, "config.json")

DEFAULT_MAX_DOWNLOAD_MBPS = 30.0
DEFAULT_MAX_UPLOAD_MBPS = 10.0


def mbps_to_bytes_per_sec(mbps: float) -> int:
    """將 Mbps (Megabits/sec) 換算為 Bytes/sec；若 <= 0 則回傳 0（不限速）。"""
    if mbps is None or mbps <= 0:
        return 0
    return int(float(mbps) * 1_000_000 / 8)


class TokenBucketRateLimiter:
    """執行緒安全的 Token Bucket 速率限制器，支援多執行緒併發節流。"""

    def __init__(self, rate_bytes_per_sec: float = 0.0, capacity: float | None = None):
        self._lock = threading.Lock()
        self._rate = 0.0
        self._capacity = 0.0
        self._tokens = 0.0
        self._last_time = time.monotonic()
        self.set_rate(rate_bytes_per_sec, capacity=capacity)

    @property
    def rate(self) -> float:
        return self._rate

    def set_rate(self, rate_bytes_per_sec: float, capacity: float | None = None) -> None:
        """動態更新限速（bytes/s）；<= 0 代表不限速。"""
        with self._lock:
            new_rate = float(rate_bytes_per_sec) if rate_bytes_per_sec and rate_bytes_per_sec > 0 else 0.0
            if new_rate <= 0:
                self._rate = 0.0
                self._capacity = 0.0
                self._tokens = 0.0
                self._last_time = time.monotonic()
                return

            new_cap = float(capacity) if capacity and capacity > 0 else max(new_rate * 0.5, 65536.0)
            if new_rate != self._rate or new_cap != self._capacity:
                self._rate = new_rate
                self._capacity = new_cap
                self._tokens = min(self._tokens, self._capacity) if self._tokens > 0 else self._capacity
                self._last_time = time.monotonic()

    def acquire(self, num_bytes: int) -> float:
        """消耗指定位元組數的配額，必要時休眠等待。回傳實際休眠秒數。"""
        if num_bytes <= 0:
            return 0.0

        total_slept = 0.0
        remaining = float(num_bytes)

        while remaining > 0:
            sleep_for = 0.0
            with self._lock:
                if self._rate <= 0:
                    return total_slept

                now = time.monotonic()
                elapsed = max(0.0, now - self._last_time)
                self._last_time = now
                self._tokens = min(self._capacity, self._tokens + elapsed * self._rate)

                take = min(remaining, self._capacity)
                if self._tokens >= take:
                    self._tokens -= take
                    remaining -= take
                else:
                    deficit = take - self._tokens
                    self._tokens = 0.0
                    remaining -= take
                    sleep_for = deficit / self._rate

            if sleep_for > 0:
                time.sleep(sleep_for)
                total_slept += sleep_for

        return total_slept


_download_limiter = TokenBucketRateLimiter(0.0)
_upload_limiter = TokenBucketRateLimiter(0.0)


def get_rate_limit_config(config_path: str | None = None) -> dict:
    """從 config.json 讀取目前限速設定，未設定時回傳預設值。"""
    path = config_path or CONFIG_FILE
    data = {}
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, dict):
                    data = loaded
        except Exception:
            pass

    return {
        "rate_limit_enabled": bool(data.get("rate_limit_enabled", False)),
        "max_download_mbps": float(data.get("max_download_mbps", DEFAULT_MAX_DOWNLOAD_MBPS)),
        "max_upload_mbps": float(data.get("max_upload_mbps", DEFAULT_MAX_UPLOAD_MBPS)),
    }


def get_download_ratelimit_bytes(config_path: str | None = None) -> int | None:
    """若限速開啟，回傳下載上限（bytes/s）；否則回傳 None。"""
    cfg = get_rate_limit_config(config_path)
    if not cfg["rate_limit_enabled"]:
        return None
    bps = mbps_to_bytes_per_sec(cfg["max_download_mbps"])
    return bps if bps > 0 else None


def get_upload_ratelimit_bytes(config_path: str | None = None) -> int | None:
    """若限速開啟，回傳上傳上限（bytes/s）；否則回傳 None。"""
    cfg = get_rate_limit_config(config_path)
    if not cfg["rate_limit_enabled"]:
        return None
    bps = mbps_to_bytes_per_sec(cfg["max_upload_mbps"])
    return bps if bps > 0 else None


def get_download_limiter(config_path: str | None = None) -> TokenBucketRateLimiter:
    """取得並同步最新下載限速器實例。"""
    bps = get_download_ratelimit_bytes(config_path) or 0
    _download_limiter.set_rate(bps)
    return _download_limiter


def get_upload_limiter(config_path: str | None = None) -> TokenBucketRateLimiter:
    """取得並同步最新上傳限速器實例。"""
    bps = get_upload_ratelimit_bytes(config_path) or 0
    _upload_limiter.set_rate(bps)
    return _upload_limiter
