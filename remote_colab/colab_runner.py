# -*- coding: utf-8 -*-
"""
Colab CLI 遠端調度模組

提供純指令建構器、設定與任務正規化工具，以及完整的 Colab 遠端執行調度生命週期管理：
1. 驗證任務、colab CLI 執行檔與 rclone.conf 是否就緒（配置失敗回傳 exit_code=2，不浪費 VM）
2. 支援雙模式執行：
   - new -> upload (rclone.conf, tasks.json) -> exec (remote_dl.py) -> stop
   - run（單一自包含腳本）
3. 解析 @@REMOTE_DL@@{...} 結構化事件並確保 finally 必然釋放 Colab Session
"""

from __future__ import annotations

import base64
from dataclasses import asdict, dataclass, field
import json
import os
import pwd
import shutil
import subprocess
import tempfile
from typing import Any, Callable, Sequence
import uuid

EVENT_PREFIX = "@@REMOTE_DL@@"


@dataclass
class RemoteMediaTask:
    """遠端下載媒體任務結構。"""

    title: str
    m3u8_url: str
    headers: dict[str, str] = field(default_factory=dict)
    ext: str = "mp4"
    source_url: str = ""
    backup_urls: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """轉換為可序列化字典。"""
        return asdict(self)


@dataclass
class RemoteColabConfig:
    """Colab 遠端執行設定。"""

    rclone_conf_path: str | None = None
    rclone_remote: str = "gdrive:MediaDownload"
    session_name: str | None = None
    gpu: str | None = None
    timeout: int = 1800
    use_colab_run: bool = False
    colab_bin: str | None = None
    config_path: str | None = None


@dataclass
class RemoteColabResult:
    """Colab 遠端執行結果。"""

    ok: bool
    exit_code: int
    session_name: str
    succeeded: list[dict[str, Any]] = field(default_factory=list)
    failed: list[dict[str, Any]] = field(default_factory=list)
    error: str = ""
    logs: list[str] = field(default_factory=list)


def _get_real_home() -> str:
    """取得實際使用者的家目錄（相容環境變數 HOME 被覆寫的情境）。"""
    try:
        return pwd.getpwuid(os.getuid()).pw_dir
    except Exception:
        return os.path.expanduser("~")


def find_colab_bin() -> str | None:
    """尋找可用的 colab CLI 執行檔路徑。"""
    which_path = shutil.which("colab")
    if which_path and os.path.isfile(which_path) and os.access(which_path, os.X_OK):
        return which_path

    candidates = [
        os.path.expanduser("~/.local/bin/colab"),
        os.path.join(_get_real_home(), ".local", "bin", "colab"),
        "/opt/homebrew/bin/colab",
        "/usr/local/bin/colab",
    ]
    seen: set[str] = set()
    for candidate in candidates:
        if candidate in seen:
            continue
        seen.add(candidate)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def resolve_rclone_conf(path: str | None = None) -> str:
    """解析 rclone.conf 路徑，優先使用傳入值，否則回退至預設或真實家目錄路徑。"""
    if path and str(path).strip():
        return os.path.expanduser(str(path).strip())

    expanded_default = os.path.expanduser("~/.config/rclone/rclone.conf")
    if os.path.isfile(expanded_default):
        return expanded_default

    real_home_conf = os.path.join(_get_real_home(), ".config", "rclone", "rclone.conf")
    if os.path.isfile(real_home_conf):
        return real_home_conf

    return expanded_default


def normalize_tasks(
    tasks: RemoteMediaTask | dict[str, Any] | Sequence[RemoteMediaTask | dict[str, Any]],
) -> list[RemoteMediaTask]:
    """將單一或多個任務物件正規化為 RemoteMediaTask 串列，並驗證 m3u8_url 非空。"""
    if tasks is None or isinstance(tasks, (str, bytes)):
        raise ValueError("tasks 必須為任務物件、字典或其序列")

    raw_items: Sequence[RemoteMediaTask | dict[str, Any]]
    if isinstance(tasks, (RemoteMediaTask, dict)):
        raw_items = [tasks]
    elif isinstance(tasks, Sequence):
        raw_items = tasks
    else:
        raise TypeError(f"不支援的 tasks 型別: {type(tasks).__name__}")

    if not raw_items:
        raise ValueError("tasks 不可為空")

    normalized: list[RemoteMediaTask] = []
    for idx, item in enumerate(raw_items):
        if isinstance(item, RemoteMediaTask):
            m3u8_url = str(item.m3u8_url or "").strip()
            if not m3u8_url:
                raise ValueError(f"任務 index={idx} 缺少有效的 m3u8_url")
            title = str(item.title or "").strip() or f"media_{idx}"
            headers = {str(k): str(v) for k, v in (item.headers or {}).items()}
            ext = str(item.ext or "mp4").lstrip(".") or "mp4"
            source_url = str(item.source_url or "")
            backup_urls = [str(u).strip() for u in (item.backup_urls or []) if str(u).strip()]
            normalized.append(
                RemoteMediaTask(
                    title=title,
                    m3u8_url=m3u8_url,
                    headers=headers,
                    ext=ext,
                    source_url=source_url,
                    backup_urls=backup_urls,
                )
            )
        elif isinstance(item, dict):
            m3u8_url = str(item.get("m3u8_url") or item.get("url") or "").strip()
            if not m3u8_url:
                raise ValueError(f"任務 index={idx} 缺少有效的 m3u8_url（或 url）")
            title = str(item.get("title") or "").strip() or f"media_{idx}"
            raw_headers = item.get("headers") or {}
            if not isinstance(raw_headers, dict):
                raise ValueError(f"任務 index={idx} 的 headers 必須為 dict")
            headers = {str(k): str(v) for k, v in raw_headers.items()}
            ext = str(item.get("ext") or "mp4").lstrip(".") or "mp4"
            source_url = str(item.get("source_url") or "")
            raw_backups = item.get("backup_urls") or []
            backup_urls = [str(u).strip() for u in raw_backups if str(u).strip()]
            normalized.append(
                RemoteMediaTask(
                    title=title,
                    m3u8_url=m3u8_url,
                    headers=headers,
                    ext=ext,
                    source_url=source_url,
                    backup_urls=backup_urls,
                )
            )
        else:
            raise TypeError(f"任務 index={idx} 型別無效: {type(item).__name__}")

    return normalized


def _with_global_flags(
    colab_bin: str,
    config_path: str | None,
    subcommand_args: list[str],
) -> list[str]:
    """組合 colab CLI 全域參數（如 --config）與子指令參數。"""
    cmd = [colab_bin]
    if config_path:
        cmd.extend(["--config", config_path])
    cmd.extend(subcommand_args)
    return cmd


def build_new_cmd(
    colab_bin: str,
    session_name: str,
    gpu: str | None = None,
    config_path: str | None = None,
) -> list[str]:
    """建構 `colab new` 指令。"""
    args = ["new", "-s", session_name]
    if gpu:
        args.extend(["--gpu", gpu])
    return _with_global_flags(colab_bin, config_path, args)


def build_upload_cmd(
    colab_bin: str,
    session_name: str,
    local_path: str,
    remote_path: str,
    config_path: str | None = None,
) -> list[str]:
    """建構 `colab upload` 指令。"""
    args = ["upload", "-s", session_name, local_path, remote_path]
    return _with_global_flags(colab_bin, config_path, args)


def build_exec_cmd(
    colab_bin: str,
    session_name: str,
    script_path: str,
    timeout: int = 1800,
    config_path: str | None = None,
) -> list[str]:
    """建構 `colab exec` 指令。"""
    args = ["exec", "-s", session_name, "--timeout", str(int(timeout)), "-f", script_path]
    return _with_global_flags(colab_bin, config_path, args)


def build_run_cmd(
    colab_bin: str,
    session_name: str,
    script_path: str,
    gpu: str | None = None,
    config_path: str | None = None,
) -> list[str]:
    """建構 `colab run` 指令。"""
    args = ["run", "-s", session_name]
    if gpu:
        args.extend(["--gpu", gpu])
    args.append(script_path)
    return _with_global_flags(colab_bin, config_path, args)


def build_stop_cmd(
    colab_bin: str,
    session_name: str,
    config_path: str | None = None,
) -> list[str]:
    """建構 `colab stop` 指令。"""
    args = ["stop", "-s", session_name]
    return _with_global_flags(colab_bin, config_path, args)


def _generate_session_name(session_name: str | None) -> str:
    """取得或自動產生隨機 Colab Session 名稱。"""
    cleaned = (session_name or "").strip()
    return cleaned or f"media-dl-{uuid.uuid4().hex[:6]}"


def _build_self_contained_run_script(
    rclone_conf_bytes: bytes,
    tasks_payload: dict[str, Any],
    remote_dl_source: str,
) -> str:
    """產生供 `colab run` 單檔執行的自包含 Python 腳本。"""
    rclone_b64 = base64.b64encode(rclone_conf_bytes).decode("ascii")
    tasks_b64 = base64.b64encode(
        json.dumps(tasks_payload, ensure_ascii=False).encode("utf-8")
    ).decode("ascii")
    remote_dl_b64 = base64.b64encode(remote_dl_source.encode("utf-8")).decode("ascii")

    return (
        "# -*- coding: utf-8 -*-\n"
        "import base64\n"
        "import os\n"
        "import sys\n"
        "\n"
        f"_RCLONE_B64 = {rclone_b64!r}\n"
        f"_TASKS_B64 = {tasks_b64!r}\n"
        f"_REMOTE_DL_B64 = {remote_dl_b64!r}\n"
        "\n"
        "os.makedirs('/content', exist_ok=True)\n"
        "with open('/content/rclone.conf', 'wb') as _f:\n"
        "    _f.write(base64.b64decode(_RCLONE_B64))\n"
        "try:\n"
        "    os.chmod('/content/rclone.conf', 0o600)\n"
        "except OSError:\n"
        "    pass\n"
        "with open('/content/tasks.json', 'wb') as _f:\n"
        "    _f.write(base64.b64decode(_TASKS_B64))\n"
        "\n"
        "_src = base64.b64decode(_REMOTE_DL_B64).decode('utf-8')\n"
        "_ns = {'__name__': 'remote_dl', '__file__': '/content/remote_dl.py'}\n"
        "exec(compile(_src, '/content/remote_dl.py', 'exec'), _ns)\n"
        "sys.exit(_ns['main'](['--tasks', '/content/tasks.json', '--rclone-conf', '/content/rclone.conf']))\n"
    )


class _ExecutionTracker:
    """追蹤輸出日誌並解析 @@REMOTE_DL@@ 事件。"""

    def __init__(self, on_log: Callable[[str], None] | None = None) -> None:
        self.on_log = on_log
        self.logs: list[str] = []
        self.succeeded: list[dict[str, Any]] = []
        self.failed: list[dict[str, Any]] = []
        self.summary_ok: bool | None = None
        self.event_errors: list[str] = []
        self._has_summary = False

    def emit(self, line: str) -> None:
        """記錄單行日誌並觸發回呼。"""
        self.logs.append(line)
        if self.on_log is not None:
            try:
                self.on_log(line)
            except Exception:
                pass

    def consume_output(self, stdout: str | None, stderr: str | None) -> None:
        """處理子行程標準輸出與標準錯誤內容，解析結構化事件。"""
        for stream_text in (stdout or "", stderr or ""):
            for raw_line in stream_text.splitlines():
                line = raw_line.rstrip("\r\n")
                if not line:
                    continue
                self.emit(line)
                self._parse_line(line)

    def _parse_line(self, line: str) -> None:
        idx = line.find(EVENT_PREFIX)
        if idx == -1:
            return
        payload_str = line[idx + len(EVENT_PREFIX) :].strip()
        if not payload_str:
            return
        try:
            data = json.loads(payload_str)
        except json.JSONDecodeError:
            return
        if not isinstance(data, dict):
            return

        event = data.get("event")
        if event == "task_done" and not self._has_summary:
            self.succeeded.append(data)
        elif event == "task_fail" and not self._has_summary:
            self.failed.append(data)
        elif event == "error":
            err = str(data.get("error") or "").strip()
            if err:
                self.event_errors.append(err)
        elif event == "summary":
            self._has_summary = True
            if isinstance(data.get("succeeded"), list):
                self.succeeded = list(data["succeeded"])
            if isinstance(data.get("failed"), list):
                self.failed = list(data["failed"])
            if "ok" in data:
                self.summary_ok = bool(data["ok"])


def _safe_stop_session(
    colab_bin: str,
    session_name: str,
    config_path: str | None,
    tracker: _ExecutionTracker,
) -> None:
    """安全釋放 Colab Session，僅記錄異常而不拋出例外。"""
    stop_cmd = build_stop_cmd(colab_bin, session_name, config_path=config_path)
    tracker.emit(f"[colab_runner] 釋放遠端 Session: {session_name}")
    try:
        stop_res = subprocess.run(
            stop_cmd,
            capture_output=True,
            text=True,
            timeout=120,
        )
        tracker.consume_output(stop_res.stdout, stop_res.stderr)
        if stop_res.returncode != 0:
            tracker.emit(
                f"[colab_runner] 警告：colab stop 回傳非零狀態碼 ({stop_res.returncode})"
            )
    except Exception as exc:
        tracker.emit(f"[colab_runner] 警告：釋放 Session 發生例外: {exc}")


def _extract_failure_detail(res: subprocess.CompletedProcess[str], fallback: str) -> str:
    """從失敗的 CompletedProcess 擷取精簡錯誤訊息。"""
    combined = ((res.stderr or "") + "\n" + (res.stdout or "")).strip()
    if not combined:
        return f"{fallback} (exit_code={res.returncode})"
    tail = [ln.strip() for ln in combined.splitlines() if ln.strip()][-3:]
    return " | ".join(tail) or f"{fallback} (exit_code={res.returncode})"


def dispatch_remote_colab(
    tasks: RemoteMediaTask | dict[str, Any] | Sequence[RemoteMediaTask | dict[str, Any]],
    config: RemoteColabConfig | None = None,
    on_log: Callable[[str], None] | None = None,
) -> RemoteColabResult:
    """驗證設定並將媒體下載任務調度至 Google Colab 遠端執行。"""
    cfg = config or RemoteColabConfig()
    session_name = _generate_session_name(cfg.session_name)
    tracker = _ExecutionTracker(on_log=on_log)

    # 1. 前置驗證（不建立任何 VM）
    try:
        normalized_tasks = normalize_tasks(tasks)
    except (ValueError, TypeError) as exc:
        err = f"任務驗證失敗: {exc}"
        tracker.emit(err)
        return RemoteColabResult(
            ok=False,
            exit_code=2,
            session_name=session_name,
            error=err,
            logs=tracker.logs,
        )

    colab_bin = (cfg.colab_bin or "").strip() or find_colab_bin()
    if not colab_bin:
        err = "找不到 colab CLI 執行檔，請確認已安裝 google-colab-cli"
        tracker.emit(err)
        return RemoteColabResult(
            ok=False,
            exit_code=2,
            session_name=session_name,
            error=err,
            logs=tracker.logs,
        )

    rclone_conf = resolve_rclone_conf(cfg.rclone_conf_path)
    if not os.path.isfile(rclone_conf):
        err = f"找不到 rclone 設定檔: {rclone_conf}"
        tracker.emit(err)
        return RemoteColabResult(
            ok=False,
            exit_code=2,
            session_name=session_name,
            error=err,
            logs=tracker.logs,
        )

    remote_dl_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "remote_dl.py")
    if not os.path.isfile(remote_dl_path):
        err = f"找不到遠端執行腳本: {remote_dl_path}"
        tracker.emit(err)
        return RemoteColabResult(
            ok=False,
            exit_code=2,
            session_name=session_name,
            error=err,
            logs=tracker.logs,
        )

    tasks_payload: dict[str, Any] = {
        "rclone_remote": cfg.rclone_remote,
        "tasks": [t.to_dict() for t in normalized_tasks],
    }

    # 2. 模式分支：use_colab_run=True（單指令執行）
    if cfg.use_colab_run:
        return _dispatch_via_colab_run(
            colab_bin=colab_bin,
            session_name=session_name,
            cfg=cfg,
            rclone_conf=rclone_conf,
            tasks_payload=tasks_payload,
            remote_dl_path=remote_dl_path,
            tracker=tracker,
        )

    # 3. 模式分支：use_colab_run=False（new -> upload -> exec -> finally stop）
    return _dispatch_via_session(
        colab_bin=colab_bin,
        session_name=session_name,
        cfg=cfg,
        rclone_conf=rclone_conf,
        tasks_payload=tasks_payload,
        remote_dl_path=remote_dl_path,
        tracker=tracker,
    )


def _dispatch_via_colab_run(
    colab_bin: str,
    session_name: str,
    cfg: RemoteColabConfig,
    rclone_conf: str,
    tasks_payload: dict[str, Any],
    remote_dl_path: str,
    tracker: _ExecutionTracker,
) -> RemoteColabResult:
    """使用 `colab run` 執行自包含腳本，並在錯誤時於 finally 嘗試釋放 Session。"""
    need_cleanup_stop = False
    exit_code = 1
    error = ""

    try:
        with open(rclone_conf, "rb") as fh:
            rclone_bytes = fh.read()
        with open(remote_dl_path, "r", encoding="utf-8") as fh:
            remote_dl_source = fh.read()

        script_content = _build_self_contained_run_script(
            rclone_conf_bytes=rclone_bytes,
            tasks_payload=tasks_payload,
            remote_dl_source=remote_dl_source,
        )

        with tempfile.TemporaryDirectory(prefix="colab_run_") as tmp_dir:
            runner_path = os.path.join(tmp_dir, "run_job.py")
            with open(runner_path, "w", encoding="utf-8") as fh:
                fh.write(script_content)

            run_cmd = build_run_cmd(
                colab_bin,
                session_name,
                runner_path,
                gpu=cfg.gpu,
                config_path=cfg.config_path,
            )
            tracker.emit(f"[colab_runner] 啟動 colab run (session={session_name})")
            res = subprocess.run(
                run_cmd,
                capture_output=True,
                text=True,
                timeout=cfg.timeout,
            )
            tracker.consume_output(res.stdout, res.stderr)
            exit_code = res.returncode
            if res.returncode != 0:
                need_cleanup_stop = True
                error = _extract_failure_detail(res, "colab run 執行失敗")
    except subprocess.TimeoutExpired as exc:
        need_cleanup_stop = True
        exit_code = 124
        error = f"colab run 逾時 ({cfg.timeout}s): {exc}"
        tracker.emit(error)
    except Exception as exc:
        need_cleanup_stop = True
        exit_code = 1
        error = f"colab run 發生例外: {exc}"
        tracker.emit(error)
    finally:
        if need_cleanup_stop:
            _safe_stop_session(colab_bin, session_name, cfg.config_path, tracker)

    return _finalize_result(session_name, exit_code, error, tracker)


def _dispatch_via_session(
    colab_bin: str,
    session_name: str,
    cfg: RemoteColabConfig,
    rclone_conf: str,
    tasks_payload: dict[str, Any],
    remote_dl_path: str,
    tracker: _ExecutionTracker,
) -> RemoteColabResult:
    """使用 `new -> upload -> exec -> stop` 完整生命週期調度執行。"""
    new_cmd = build_new_cmd(
        colab_bin,
        session_name,
        gpu=cfg.gpu,
        config_path=cfg.config_path,
    )
    tracker.emit(f"[colab_runner] 建立遠端 Session: {session_name}")
    try:
        new_res = subprocess.run(
            new_cmd,
            capture_output=True,
            text=True,
            timeout=min(max(int(cfg.timeout), 60), 300),
        )
    except subprocess.TimeoutExpired as exc:
        err = f"建立 Colab Session 逾時: {exc}"
        tracker.emit(err)
        return RemoteColabResult(
            ok=False,
            exit_code=124,
            session_name=session_name,
            error=err,
            logs=tracker.logs,
        )
    except Exception as exc:
        err = f"建立 Colab Session 失敗: {exc}"
        tracker.emit(err)
        return RemoteColabResult(
            ok=False,
            exit_code=1,
            session_name=session_name,
            error=err,
            logs=tracker.logs,
        )

    tracker.consume_output(new_res.stdout, new_res.stderr)
    if new_res.returncode != 0:
        err = _extract_failure_detail(new_res, "建立 Colab Session 失敗")
        return RemoteColabResult(
            ok=False,
            exit_code=new_res.returncode or 1,
            session_name=session_name,
            error=err,
            logs=tracker.logs,
        )

    session_created = True
    exit_code = 1
    error = ""

    try:
        # 上傳 rclone.conf
        upload_conf_cmd = build_upload_cmd(
            colab_bin,
            session_name,
            rclone_conf,
            "/content/rclone.conf",
            config_path=cfg.config_path,
        )
        tracker.emit("[colab_runner] 上傳 rclone.conf 至 /content/rclone.conf")
        up_conf_res = subprocess.run(
            upload_conf_cmd,
            capture_output=True,
            text=True,
            timeout=120,
        )
        tracker.consume_output(up_conf_res.stdout, up_conf_res.stderr)
        if up_conf_res.returncode != 0:
            exit_code = up_conf_res.returncode or 1
            error = _extract_failure_detail(up_conf_res, "上傳 rclone.conf 失敗")
            return _finalize_result(session_name, exit_code, error, tracker)

        # 建立並上傳 tasks.json
        with tempfile.TemporaryDirectory(prefix="colab_tasks_") as tmp_dir:
            tasks_json_path = os.path.join(tmp_dir, "tasks.json")
            with open(tasks_json_path, "w", encoding="utf-8") as fh:
                json.dump(tasks_payload, fh, ensure_ascii=False, indent=2)

            upload_tasks_cmd = build_upload_cmd(
                colab_bin,
                session_name,
                tasks_json_path,
                "/content/tasks.json",
                config_path=cfg.config_path,
            )
            tracker.emit("[colab_runner] 上傳 tasks.json 至 /content/tasks.json")
            up_tasks_res = subprocess.run(
                upload_tasks_cmd,
                capture_output=True,
                text=True,
                timeout=120,
            )
            tracker.consume_output(up_tasks_res.stdout, up_tasks_res.stderr)
            if up_tasks_res.returncode != 0:
                exit_code = up_tasks_res.returncode or 1
                error = _extract_failure_detail(up_tasks_res, "上傳 tasks.json 失敗")
                return _finalize_result(session_name, exit_code, error, tracker)

        # 執行 remote_dl.py
        exec_cmd = build_exec_cmd(
            colab_bin,
            session_name,
            remote_dl_path,
            timeout=cfg.timeout,
            config_path=cfg.config_path,
        )
        tracker.emit(f"[colab_runner] 執行遠端腳本 (timeout={cfg.timeout}s)")
        exec_res = subprocess.run(
            exec_cmd,
            capture_output=True,
            text=True,
            timeout=cfg.timeout + 60,
        )
        tracker.consume_output(exec_res.stdout, exec_res.stderr)
        exit_code = exec_res.returncode
        if exec_res.returncode != 0:
            error = _extract_failure_detail(exec_res, "遠端執行 remote_dl.py 失敗")

    except subprocess.TimeoutExpired as exc:
        exit_code = 124
        error = f"遠端執行逾時 ({cfg.timeout}s): {exc}"
        tracker.emit(error)
    except Exception as exc:
        exit_code = 1
        error = f"遠端執行過程發生例外: {exc}"
        tracker.emit(error)
    finally:
        if session_created:
            _safe_stop_session(colab_bin, session_name, cfg.config_path, tracker)

    return _finalize_result(session_name, exit_code, error, tracker)


def _finalize_result(
    session_name: str,
    exit_code: int,
    error: str,
    tracker: _ExecutionTracker,
) -> RemoteColabResult:
    """整合狀態碼與結構化事件產生最終 RemoteColabResult。"""
    combined_error = error
    if not combined_error and tracker.event_errors:
        combined_error = " | ".join(tracker.event_errors)
    if not combined_error and tracker.failed:
        first_err = tracker.failed[0].get("error") or "部分遠端任務下載失敗"
        combined_error = str(first_err)

    has_failure = bool(tracker.failed) or (tracker.summary_ok is False)
    final_exit = exit_code
    if final_exit == 0 and (has_failure or bool(tracker.event_errors)):
        final_exit = 1

    ok = (final_exit == 0) and (not has_failure) and (not combined_error)
    return RemoteColabResult(
        ok=ok,
        exit_code=final_exit,
        session_name=session_name,
        succeeded=tracker.succeeded,
        failed=tracker.failed,
        error=combined_error,
        logs=tracker.logs,
    )
