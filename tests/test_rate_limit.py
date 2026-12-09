# -*- coding: utf-8 -*-
"""單元測試：驗證 core.rate_limiter 的換算、Token Bucket 限速與設定讀取。"""

import json
import os
import tempfile
import threading
import unittest
from unittest.mock import patch

from core.rate_limiter import (
    DEFAULT_MAX_DOWNLOAD_MBPS,
    DEFAULT_MAX_UPLOAD_MBPS,
    TokenBucketRateLimiter,
    get_download_limiter,
    get_download_ratelimit_bytes,
    get_rate_limit_config,
    get_upload_limiter,
    get_upload_ratelimit_bytes,
    mbps_to_bytes_per_sec,
)


class TestMbpsToBytesPerSec(unittest.TestCase):
    def test_standard_conversions(self):
        self.assertEqual(mbps_to_bytes_per_sec(30.0), 3_750_000)
        self.assertEqual(mbps_to_bytes_per_sec(10.0), 1_250_000)

    def test_zero_negative_and_none(self):
        self.assertEqual(mbps_to_bytes_per_sec(0), 0)
        self.assertEqual(mbps_to_bytes_per_sec(0.0), 0)
        self.assertEqual(mbps_to_bytes_per_sec(-1), 0)
        self.assertEqual(mbps_to_bytes_per_sec(-12.5), 0)
        self.assertEqual(mbps_to_bytes_per_sec(None), 0)


class TestTokenBucketRateLimiter(unittest.TestCase):
    def test_disabled_rate_returns_zero_without_sleep(self):
        limiter = TokenBucketRateLimiter(0.0)
        with patch("core.rate_limiter.time.sleep") as mock_sleep:
            slept = limiter.acquire(10_000_000)

        self.assertEqual(slept, 0.0)
        mock_sleep.assert_not_called()

    def test_non_positive_acquire_returns_zero_without_sleep(self):
        limiter = TokenBucketRateLimiter(1_000_000, capacity=100_000)
        with patch("core.rate_limiter.time.sleep") as mock_sleep:
            self.assertEqual(limiter.acquire(0), 0.0)
            self.assertEqual(limiter.acquire(-500), 0.0)

        mock_sleep.assert_not_called()

    def test_acquire_exceeding_capacity_triggers_sleep(self):
        clock = [100.0]
        sleep_calls = []

        def fake_monotonic():
            return clock[0]

        def fake_sleep(seconds):
            sleep_calls.append(seconds)
            clock[0] += seconds

        with (
            patch("core.rate_limiter.time.monotonic", side_effect=fake_monotonic),
            patch("core.rate_limiter.time.sleep", side_effect=fake_sleep),
        ):
            limiter = TokenBucketRateLimiter(rate_bytes_per_sec=1_000_000, capacity=100_000)

            # 首次取得等於 capacity 的配額，應直接消耗初始代幣而不休眠
            first_sleep = limiter.acquire(100_000)
            self.assertEqual(first_sleep, 0.0)
            self.assertEqual(sleep_calls, [])

            # 連續再次取得 100,000 bytes，桶已空，應觸發 sleep(0.1)
            second_sleep = limiter.acquire(100_000)
            self.assertAlmostEqual(second_sleep, 0.1, places=6)
            self.assertEqual(len(sleep_calls), 1)
            self.assertAlmostEqual(sleep_calls[0], 0.1, places=6)

            # 單次取得遠大於 capacity 的配額（250,000 bytes）亦會觸發多次扣款與休眠
            sleep_calls.clear()
            third_sleep = limiter.acquire(250_000)
            self.assertGreater(third_sleep, 0.0)
            self.assertGreaterEqual(len(sleep_calls), 1)
            self.assertTrue(all(sec > 0.0 for sec in sleep_calls))

    def test_set_rate_updates_and_disables(self):
        limiter = TokenBucketRateLimiter(1_000_000, capacity=100_000)
        self.assertEqual(limiter.rate, 1_000_000.0)

        limiter.set_rate(0.0)
        self.assertEqual(limiter.rate, 0.0)

        with patch("core.rate_limiter.time.sleep") as mock_sleep:
            self.assertEqual(limiter.acquire(5_000_000), 0.0)
        mock_sleep.assert_not_called()

    def test_concurrent_acquire_is_thread_safe(self):
        limiter = TokenBucketRateLimiter(rate_bytes_per_sec=5_000_000, capacity=50_000)
        errors = []
        delays = []
        result_lock = threading.Lock()

        def worker():
            try:
                for _ in range(3):
                    delayed = limiter.acquire(20_000)
                    with result_lock:
                        delays.append(delayed)
            except Exception as exc:
                with result_lock:
                    errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5.0)
            self.assertFalse(t.is_alive(), "Thread did not finish within timeout")

        self.assertEqual(errors, [])
        self.assertEqual(len(delays), 24)
        self.assertTrue(all(isinstance(d, float) and d >= 0.0 for d in delays))


class TestRateLimitConfig(unittest.TestCase):
    def test_missing_config_returns_defaults_and_none(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            config_path = os.path.join(tmp_dir, "config.json")
            cfg = get_rate_limit_config(config_path)

            self.assertEqual(
                cfg,
                {
                    "rate_limit_enabled": False,
                    "max_download_mbps": DEFAULT_MAX_DOWNLOAD_MBPS,
                    "max_upload_mbps": DEFAULT_MAX_UPLOAD_MBPS,
                },
            )
            self.assertIsNone(get_download_ratelimit_bytes(config_path))
            self.assertIsNone(get_upload_ratelimit_bytes(config_path))

    def test_disabled_config_returns_none(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            config_path = os.path.join(tmp_dir, "config.json")
            with open(config_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "rate_limit_enabled": False,
                        "max_download_mbps": 30.0,
                        "max_upload_mbps": 10.0,
                    },
                    f,
                )

            self.assertIsNone(get_download_ratelimit_bytes(config_path))
            self.assertIsNone(get_upload_ratelimit_bytes(config_path))

    def test_enabled_config_returns_converted_bytes(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            config_path = os.path.join(tmp_dir, "config.json")
            with open(config_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "rate_limit_enabled": True,
                        "max_download_mbps": 30.0,
                        "max_upload_mbps": 10.0,
                    },
                    f,
                )

            cfg = get_rate_limit_config(config_path)
            self.assertTrue(cfg["rate_limit_enabled"])
            self.assertEqual(cfg["max_download_mbps"], 30.0)
            self.assertEqual(cfg["max_upload_mbps"], 10.0)
            self.assertEqual(get_download_ratelimit_bytes(config_path), 3_750_000)
            self.assertEqual(get_upload_ratelimit_bytes(config_path), 1_250_000)

            dl_limiter = None
            ul_limiter = None
            try:
                dl_limiter = get_download_limiter(config_path)
                ul_limiter = get_upload_limiter(config_path)
                self.assertEqual(dl_limiter.rate, 3_750_000.0)
                self.assertEqual(ul_limiter.rate, 1_250_000.0)
            finally:
                if dl_limiter is not None:
                    dl_limiter.set_rate(0.0)
                if ul_limiter is not None:
                    ul_limiter.set_rate(0.0)

    def test_invalid_json_and_non_positive_mbps_return_none(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            bad_json_path = os.path.join(tmp_dir, "bad_config.json")
            with open(bad_json_path, "w", encoding="utf-8") as f:
                f.write("{invalid json")

            self.assertFalse(get_rate_limit_config(bad_json_path)["rate_limit_enabled"])
            self.assertIsNone(get_download_ratelimit_bytes(bad_json_path))
            self.assertIsNone(get_upload_ratelimit_bytes(bad_json_path))

            zero_path = os.path.join(tmp_dir, "zero_config.json")
            with open(zero_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "rate_limit_enabled": True,
                        "max_download_mbps": 0,
                        "max_upload_mbps": -5,
                    },
                    f,
                )

            self.assertIsNone(get_download_ratelimit_bytes(zero_path))
            self.assertIsNone(get_upload_ratelimit_bytes(zero_path))


if __name__ == "__main__":
    unittest.main()
