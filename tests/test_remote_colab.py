import unittest
from unittest.mock import patch, MagicMock, mock_open
import subprocess
import json
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from remote_colab import colab_runner, remote_dl
from extractor import metadata
import cli

class TestRemoteColab(unittest.TestCase):
    
    def test_build_new_cmd(self):
        self.assertEqual(colab_runner.build_new_cmd("colab", "sess", gpu="", config_path=None), ["colab", "new", "-s", "sess"])
        self.assertEqual(colab_runner.build_new_cmd("colab", "sess", gpu="T4", config_path=None), ["colab", "new", "-s", "sess", "--gpu", "T4"])
        self.assertEqual(colab_runner.build_new_cmd("colab", "sess", gpu="T4", config_path="/path/to/cfg"), ["colab", "--config", "/path/to/cfg", "new", "-s", "sess", "--gpu", "T4"])

    def test_build_upload_cmd(self):
        self.assertEqual(colab_runner.build_upload_cmd("colab", "sess1", "local.conf", "/remote/conf"), ["colab", "upload", "-s", "sess1", "local.conf", "/remote/conf"])

    def test_build_exec_cmd(self):
        self.assertEqual(colab_runner.build_exec_cmd("colab", "sess1", "python script.py"), ["colab", "exec", "-s", "sess1", "--timeout", "1800", "-f", "python script.py"])

    def test_build_run_cmd(self):
        cmd_true = colab_runner.build_run_cmd("colab", "sess1", "python script.py", gpu="T4")
        self.assertIn("colab", cmd_true)
        self.assertIn("run", cmd_true)
        self.assertIn("-s", cmd_true)
        self.assertIn("sess1", cmd_true)
        self.assertIn("--gpu", cmd_true)

        cmd_false = colab_runner.build_run_cmd("colab", "sess1", "python script.py", gpu="")
        self.assertIn("colab", cmd_false)
        self.assertIn("run", cmd_false)

    def test_build_stop_cmd(self):
        self.assertEqual(colab_runner.build_stop_cmd("colab", "sess1"), ["colab", "stop", "-s", "sess1"])

    def test_normalize_tasks(self):
        tasks = colab_runner.normalize_tasks({"url": "http://example.com/playlist.m3u8", "title": "Test"})
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0].m3u8_url, "http://example.com/playlist.m3u8")

        tasks = colab_runner.normalize_tasks([{"m3u8_url": "http://ex.com/1.m3u8"}])
        self.assertEqual(len(tasks), 1)

        with self.assertRaises(ValueError):
            colab_runner.normalize_tasks([])

        with self.assertRaises(ValueError):
            colab_runner.normalize_tasks([{"title": "No URL"}])

    @patch('os.path.exists')
    def test_dispatch_remote_colab_preflight(self, mock_exists):
        mock_exists.side_effect = lambda p: False if "rclone" in str(p) else True
        cfg = colab_runner.RemoteColabConfig(colab_bin="colab", rclone_conf_path="rclone.conf")
        res = colab_runner.dispatch_remote_colab([], config=cfg)
        self.assertFalse(res.ok)
        self.assertEqual(res.exit_code, 2)

    @patch('subprocess.run')
    @patch('os.path.isfile', return_value=True)
    @patch('os.path.exists', return_value=True)
    @patch('builtins.open', new_callable=mock_open, read_data="[gdrive]\ntype = drive\n")
    def test_dispatch_remote_colab_normal_flow(self, mock_file, mock_exists, mock_isfile, mock_sub_run):
        proc_mock = MagicMock()
        proc_mock.returncode = 0
        proc_mock.stderr = ""
        proc_mock.stdout = "Session created: sess123\n@@REMOTE_DL@@" + json.dumps({"event": "summary", "ok": True, "succeeded": [{"title": "Test"}], "failed": []}) + "\n"
        mock_sub_run.return_value = proc_mock

        tasks = [{"m3u8_url": "http://example.com/file.m3u8", "title": "Test"}]
        cfg = colab_runner.RemoteColabConfig(colab_bin="colab", rclone_conf_path="rclone.conf", use_colab_run=False)
        res = colab_runner.dispatch_remote_colab(tasks, config=cfg)
        self.assertTrue(res.ok)
        self.assertEqual(res.exit_code, 0)
        # Verify stop was called
        cmds = [call.args[0] for call in mock_sub_run.call_args_list]
        self.assertTrue(any("stop" in cmd for cmd in cmds))

    @patch('subprocess.run')
    @patch('os.path.isfile', return_value=True)
    @patch('os.path.exists', return_value=True)
    @patch('builtins.open', new_callable=mock_open, read_data="[gdrive]\ntype = drive\n")
    def test_dispatch_remote_colab_upload_failure(self, mock_file, mock_exists, mock_isfile, mock_sub_run):
        proc_new = MagicMock(returncode=0, stdout="Session created: sess123", stderr="")
        proc_fail = MagicMock(returncode=1, stdout="", stderr="Upload failed")
        mock_sub_run.side_effect = [proc_new, proc_fail, MagicMock(returncode=0, stdout="", stderr="")]

        tasks = [{"m3u8_url": "http://example.com/file.m3u8"}]
        cfg = colab_runner.RemoteColabConfig(colab_bin="colab", rclone_conf_path="rclone.conf")
        res = colab_runner.dispatch_remote_colab(tasks, config=cfg)
        self.assertFalse(res.ok)
        self.assertNotEqual(res.exit_code, 0)
        cmds = [call.args[0] for call in mock_sub_run.call_args_list]
        self.assertTrue(any("stop" in cmd for cmd in cmds))

    @patch('subprocess.run')
    @patch('os.path.isfile', return_value=True)
    @patch('os.path.exists', return_value=True)
    @patch('builtins.open', new_callable=mock_open, read_data="[gdrive]\ntype = drive\n")
    def test_dispatch_remote_colab_exec_failure(self, mock_file, mock_exists, mock_isfile, mock_sub_run):
        proc_new = MagicMock(returncode=0, stdout="Session created: sess123", stderr="")
        proc_upload = MagicMock(returncode=0, stdout="", stderr="")
        proc_exec = MagicMock(returncode=1, stdout="", stderr="Exec failed")
        mock_sub_run.side_effect = [proc_new, proc_upload, proc_upload, proc_exec, MagicMock(returncode=0, stdout="", stderr="")]

        tasks = [{"m3u8_url": "http://example.com/file.m3u8"}]
        cfg = colab_runner.RemoteColabConfig(colab_bin="colab", rclone_conf_path="rclone.conf")
        res = colab_runner.dispatch_remote_colab(tasks, config=cfg)
        self.assertFalse(res.ok)
        self.assertNotEqual(res.exit_code, 0)
        cmds = [call.args[0] for call in mock_sub_run.call_args_list]
        self.assertTrue(any("stop" in cmd for cmd in cmds))

    @patch('subprocess.run')
    def test_dispatch_remote_colab_use_run(self, mock_sub_run):
        import tempfile
        import os

        proc_run = MagicMock(
            returncode=0,
            stderr="",
            stdout="@@REMOTE_DL@@" + json.dumps({"event": "summary", "ok": True, "succeeded": [{"title": "T"}], "failed": []}) + "\n",
        )
        mock_sub_run.return_value = proc_run

        with tempfile.TemporaryDirectory() as tmpdir:
            conf_path = os.path.join(tmpdir, "rclone.conf")
            with open(conf_path, "w", encoding="utf-8") as f:
                f.write("[gdrive]\ntype = drive\n")
            tasks = [{"m3u8_url": "http://example.com/file.m3u8", "title": "T"}]
            cfg = colab_runner.RemoteColabConfig(colab_bin="colab", rclone_conf_path=conf_path, use_colab_run=True)
            res = colab_runner.dispatch_remote_colab(tasks, config=cfg)
            self.assertTrue(res.ok, res.error)
            self.assertEqual(res.exit_code, 0)

    def test_build_ffmpeg_cmd(self):
        headers = {"Referer": "http://ref.com", "User-Agent": "CustomAgent", "X-Custom": "val"}
        cmd = remote_dl.build_ffmpeg_cmd("http://example.com/index.m3u8", "output.mp4", headers=headers)
        i_idx = cmd.index("-i")
        ua_idx = cmd.index("-user_agent")
        headers_idx = cmd.index("-headers")
        
        self.assertLess(ua_idx, i_idx)
        self.assertLess(headers_idx, i_idx)
        self.assertIn("Referer: http://ref.com", cmd[headers_idx + 1])
        self.assertIn("X-Custom: val", cmd[headers_idx + 1])

    def test_sanitize_filename(self):
        self.assertEqual(remote_dl.sanitize_filename("hello/world\\test:foo"), "hello_world_test_foo")

    @patch('extractor.metadata.get_media_items')
    def test_extract_m3u8_metadata(self, mock_get_items):
        mock_get_items.return_value = [
            {"title": "Item 1", "url": "http://ex.com/1.m3u8", "headers": {}, "type": "hls"},
            {"title": "Item 2", "url": "http://ex.com/2.mp4", "headers": {}, "type": "mp4"}
        ]
        items = metadata.extract_m3u8_metadata("http://ex.com/page", only_m3u8=True)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].title, "Item 1")
        self.assertEqual(items[0].m3u8_url, "http://ex.com/1.m3u8")

    @patch('extractor.metadata.extract_m3u8_metadata')
    @patch('builtins.open', new_callable=mock_open, read_data="# Comment\n\nhttp://ex.com/batch1.m3u8\n")
    def test_extract_batch_metadata(self, mock_file, mock_extract):
        mock_extract.return_value = [metadata.MediaMetadata(title="Batch", m3u8_url="http://ex.com/batch1.m3u8", headers={})]
        items = metadata.extract_batch_metadata(["dummy.txt"], skip_errors=True)
        self.assertGreaterEqual(len(items), 1)

    def test_dump_metadata_json(self):
        meta = [metadata.MediaMetadata(title="T", m3u8_url="http://ex.com/u.m3u8", headers={"H": "V"})]
        jstr = metadata.dump_metadata_json(meta)
        data = json.loads(jstr)
        self.assertEqual(data[0]["title"], "T")
        self.assertEqual(data[0]["m3u8_url"], "http://ex.com/u.m3u8")

    @patch('cli.extract_batch_metadata')
    def test_run_cli_extract_only(self, mock_extract):
        mock_extract.return_value = [metadata.MediaMetadata(title="CLI", m3u8_url="http://ex.com/cli.m3u8", headers={})]
        code = cli.run_cli(["--extract-only", "urls.txt"])
        self.assertEqual(code, 0)

    @patch('cli.dispatch_remote_colab')
    @patch('cli.extract_batch_metadata')
    def test_run_cli_remote_colab(self, mock_extract, mock_dispatch):
        mock_extract.return_value = [metadata.MediaMetadata(title="CLI", m3u8_url="http://ex.com/cli.m3u8", headers={})]
        mock_dispatch.return_value = colab_runner.RemoteColabResult(ok=True, exit_code=0, session_name="test")
        code = cli.run_cli(["--remote-colab", "urls.txt", "--rclone-conf", "conf"])
        self.assertEqual(code, 0)

if __name__ == '__main__':
    unittest.main()
