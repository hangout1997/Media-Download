# -*- coding: utf-8 -*-
import subprocess
import unittest
from unittest.mock import patch, MagicMock
import sys
import os

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from services.colab_cli_service import run_media_task_via_colab_cli


class TestColabCliLifecycle(unittest.TestCase):

    @patch("services.colab_cli_service.find_colab_bin", return_value="/usr/local/bin/colab")
    @patch("os.path.exists", return_value=True)
    @patch("services.colab_cli_service._build_code_bundle")
    @patch("subprocess.run")
    def test_run_media_task_new_timeout_calls_stop(self, mock_subprocess_run, mock_bundle, mock_exists, mock_find):
        # a) Verify run_media_task_via_colab_cli calls colab stop -s <session_name> when colab new raises subprocess.TimeoutExpired.
        # First subprocess.run call is `colab new`, which raises TimeoutExpired.
        # Second subprocess.run call (inside except block) is `colab stop`.
        mock_subprocess_run.side_effect = [
            subprocess.TimeoutExpired(cmd=["colab", "new"], timeout=180),
            MagicMock(returncode=0, stdout="OK", stderr="")
        ]

        res = run_media_task_via_colab_cli(
            urls=["https://youtube.com/watch?v=test"],
            resolved_map={},
            token_path="/dummy/token.json"
        )

        self.assertEqual(res["status"], "failed")
        self.assertIn("超時", res["log"])
        # Verify that stop was called with session_name
        stop_called = any(
            isinstance(call.args[0], list) and "stop" in call.args[0]
            for call in mock_subprocess_run.call_args_list
        )
        self.assertTrue(stop_called)

    @patch("services.colab_cli_service.find_colab_bin", return_value="/usr/local/bin/colab")
    @patch("os.path.exists", return_value=True)
    @patch("services.colab_cli_service._build_code_bundle")
    @patch("subprocess.run")
    def test_run_media_task_upload_fail_calls_stop_in_finally(self, mock_subprocess_run, mock_bundle, mock_exists, mock_find):
        # b) Verify run_media_task_via_colab_cli calls colab stop -s <session_name> in finally when colab upload fails.
        # colab new succeeds (returncode=0), but colab upload fails (returncode=1).
        # Finally block calls colab stop.
        mock_subprocess_run.side_effect = [
            MagicMock(returncode=0, stdout="OK", stderr=""), # new
            MagicMock(returncode=1, stdout="", stderr="Upload error"), # upload bundle
            MagicMock(returncode=0, stdout="OK", stderr="") # stop in finally
        ]

        res = run_media_task_via_colab_cli(
            urls=["https://youtube.com/watch?v=test"],
            resolved_map={},
            token_path="/dummy/token.json"
        )

        self.assertEqual(res["status"], "failed")
        stop_called = any(
            isinstance(call.args[0], list) and "stop" in call.args[0]
            for call in mock_subprocess_run.call_args_list
        )
        self.assertTrue(stop_called)

    @patch("services.colab_cli_service.find_colab_bin", return_value="/usr/local/bin/colab")
    @patch("subprocess.run")
    def test_stop_all_active_colab_sessions_cleans_tracked_sessions(self, mock_subprocess_run, mock_find):
        from services import colab_cli_service

        mock_subprocess_run.return_value = MagicMock(returncode=0, stdout="OK", stderr="")
        colab_cli_service._register_active_session("media_dl_test01")
        colab_cli_service._register_active_session("media_dl_test02")

        stopped = colab_cli_service.stop_all_active_colab_sessions()
        self.assertEqual(sorted(stopped), ["media_dl_test01", "media_dl_test02"])
        self.assertEqual(len(colab_cli_service._ACTIVE_SESSIONS), 0)

    @patch("services.colab_cli_service.find_colab_bin", return_value="/usr/local/bin/colab")
    @patch("os.path.exists", return_value=True)
    @patch("services.colab_cli_service._build_code_bundle")
    @patch("subprocess.run")
    def test_run_media_task_new_base_exception_stops_and_reraises(self, mock_subprocess_run, mock_bundle, mock_exists, mock_find):
        from services import colab_cli_service

        mock_subprocess_run.side_effect = [
            KeyboardInterrupt("interrupted"),
            MagicMock(returncode=0, stdout="OK", stderr=""),
        ]

        with self.assertRaises(KeyboardInterrupt):
            run_media_task_via_colab_cli(
                urls=["https://youtube.com/watch?v=test"],
                resolved_map={},
                token_path="/dummy/token.json",
            )

        stop_called = any(
            isinstance(call.args[0], list) and "stop" in call.args[0]
            for call in mock_subprocess_run.call_args_list
        )
        self.assertTrue(stop_called)
        self.assertEqual(len(colab_cli_service._ACTIVE_SESSIONS), 0)
