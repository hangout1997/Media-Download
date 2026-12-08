# -*- coding: utf-8 -*-
"""
Colab 遠端下載執行腳本

於 Google Colab VM（/content）獨立執行之標準函式庫腳本：
1. 確保 ffmpeg 與 rclone 工具就緒（缺少時自動安裝）
2. 讀取任務清單（tasks.json）與 rclone 設定（rclone.conf）
3. 透過 ffmpeg 搭配自訂標頭下載串流至 /content/tmp_dl
4. 透過 rclone move 直接搬移至 Google Drive 並清除本地暫存
5. 輸出 @@REMOTE_DL@@ JSON 結構化事件供本地控制器解析
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from typing import Any

EVENT_PREFIX = "@@REMOTE_DL@@"
DEFAULT_TASKS_PATH = "/content/tasks.json"
DEFAULT_RCLONE_CONF_PATH = "/content/rclone.conf"
DEFAULT_TMP_DIR = "/content/tmp_dl"

_CACHED_HLS_ARGS: list[str] | None = None


def emit_event(event: str, **payload: Any) -> None:
    """輸出結構化 JSON 事件供本地端即時解析。"""
    data = {"event": event, **payload}
    print(f"{EVENT_PREFIX}{json.dumps(data, ensure_ascii=False)}", flush=True)


def sanitize_filename(title: str, fallback: str = "media") -> str:
    """清理檔名中的非法字元並限制長度。"""
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", (title or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned)
    cleaned = re.sub(r"_+", "_", cleaned).strip(" ._")
    if len(cleaned) > 120:
        cleaned = cleaned[:120].rstrip(" ._")
    return cleaned or fallback


def build_ffmpeg_headers(headers: dict[str, Any] | None) -> tuple[str | None, str]:
    """分離 User-Agent 與其他 HTTP 標頭，回傳 (user_agent, headers_str)。"""
    if not headers:
        return None, ""
    user_agent: str | None = None
    lines: list[str] = []
    for raw_key, raw_val in headers.items():
        key = str(raw_key).strip()
        val = str(raw_val).strip()
        if not key or not val:
            continue
        if key.lower() == "user-agent":
            user_agent = val
        else:
            lines.append(f"{key}: {val}\r\n")
    return user_agent, "".join(lines)


def probe_ffmpeg_hls_args() -> list[str]:
    """探測當前 ffmpeg 版本支援的 HLS demuxer 相容性參數。"""
    global _CACHED_HLS_ARGS
    if _CACHED_HLS_ARGS is not None:
        return list(_CACHED_HLS_ARGS)

    args = ["-allowed_extensions", "ALL"]
    try:
        proc = subprocess.run(
            ["ffmpeg", "-h", "demuxer=hls"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        help_text = (proc.stdout or "") + (proc.stderr or "")
        if "-allowed_segment_extensions" in help_text:
            args.extend(["-allowed_segment_extensions", "ALL"])
        if "-extension_picky" in help_text:
            args.extend(["-extension_picky", "0"])
    except Exception:
        pass
    _CACHED_HLS_ARGS = args
    return list(_CACHED_HLS_ARGS)


def build_ffmpeg_cmd(
    media_url: str,
    output_path: str,
    headers: dict[str, Any] | None = None,
    ext: str = "mp4",
    use_aac_bsf: bool = True,
    hls_args: list[str] | None = None,
) -> list[str]:
    """建構將自訂標頭置於 -i 之前的 ffmpeg 下載指令。"""
    cmd: list[str] = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "warning"]
    user_agent, headers_str = build_ffmpeg_headers(headers)
    if user_agent:
        cmd.extend(["-user_agent", user_agent])
    if headers_str:
        cmd.extend(["-headers", headers_str])
    if hls_args:
        cmd.extend(hls_args)

    cmd.extend(["-i", media_url, "-c", "copy"])
    if ext.lower().lstrip(".") == "mp4" and use_aac_bsf:
        cmd.extend(["-bsf:a", "aac_adtstoasc", "-movflags", "+faststart"])
    cmd.append(output_path)
    return cmd


def _run_shell(cmd: list[str], timeout: int = 300) -> subprocess.CompletedProcess[str]:
    """執行系統指令並捕捉輸出。"""
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=timeout,
    )


def ensure_tools() -> tuple[bool, str]:
    """檢查並自動安裝 ffmpeg 與 rclone。"""
    apt_updated = False

    def _apt_update() -> None:
        nonlocal apt_updated
        if not apt_updated:
            _run_shell(["apt-get", "update", "-qq"], timeout=180)
            apt_updated = True

    if not shutil.which("ffmpeg"):
        emit_event("install", tool="ffmpeg", status="installing")
        _apt_update()
        proc = _run_shell(["apt-get", "install", "-y", "-qq", "ffmpeg"], timeout=300)
        if not shutil.which("ffmpeg"):
            err = (proc.stderr or proc.stdout or "ffmpeg 安裝失敗").strip()
            return False, f"無法安裝 ffmpeg: {err}"

    if not shutil.which("rclone"):
        emit_event("install", tool="rclone", status="installing")
        proc = _run_shell(
            ["bash", "-c", "curl -fsSL https://rclone.org/install.sh | bash"],
            timeout=300,
        )
        if not shutil.which("rclone"):
            _apt_update()
            proc = _run_shell(["apt-get", "install", "-y", "-qq", "rclone"], timeout=300)
        if not shutil.which("rclone"):
            err = (proc.stderr or proc.stdout or "rclone 安裝失敗").strip()
            return False, f"無法安裝 rclone: {err}"

    return True, ""


def _download_with_ffmpeg(
    task: dict[str, Any],
    output_path: str,
    hls_args: list[str],
) -> tuple[bool, str, int]:
    """嘗試主網址與備援網址透過 ffmpeg 下載媒體檔案。"""
    primary_url = str(task.get("m3u8_url") or task.get("url") or "").strip()
    if not primary_url:
        return False, "缺少有效的 m3u8_url", 0

    candidates: list[str] = [primary_url]
    for backup in task.get("backup_urls") or []:
        b_url = str(backup).strip()
        if b_url and b_url not in candidates:
            candidates.append(b_url)

    headers = task.get("headers") if isinstance(task.get("headers"), dict) else {}
    ext = str(task.get("ext") or "mp4").lstrip(".").lower() or "mp4"
    last_error = "ffmpeg 下載失敗"

    for url in candidates:
        attempts = [True, False] if ext == "mp4" else [False]
        for use_aac_bsf in attempts:
            if os.path.exists(output_path):
                try:
                    os.remove(output_path)
                except OSError:
                    pass

            use_hls = "m3u8" in url.lower()
            cmd = build_ffmpeg_cmd(
                media_url=url,
                output_path=output_path,
                headers=headers,
                ext=ext,
                use_aac_bsf=use_aac_bsf,
                hls_args=hls_args if use_hls else None,
            )
            try:
                proc = _run_shell(cmd, timeout=3600)
            except Exception as exc:
                last_error = f"ffmpeg 執行例外: {exc}"
                continue

            if (
                proc.returncode == 0
                and os.path.isfile(output_path)
                and os.path.getsize(output_path) > 0
            ):
                return True, "", os.path.getsize(output_path)

            tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-5:]
            last_error = " | ".join(tail) if tail else f"ffmpeg exit={proc.returncode}"

    return False, last_error, 0


def upload_with_rclone(
    local_file: str,
    rclone_remote: str,
    rclone_conf: str,
) -> tuple[bool, str]:
    """使用 rclone move 將本地檔案搬移至 Google Drive 並自動移除本地暫存檔。"""
    cmd = [
        "rclone",
        "move",
        local_file,
        rclone_remote,
        "--config",
        rclone_conf,
        "--transfers",
        "4",
        "--stats-one-line",
    ]
    try:
        proc = _run_shell(cmd, timeout=1800)
    except Exception as exc:
        return False, f"rclone move 執行例外: {exc}"

    if proc.returncode == 0:
        return True, ""

    tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-5:]
    return False, (" | ".join(tail) if tail else f"rclone exit={proc.returncode}")


def process_tasks(
    tasks_payload: dict[str, Any],
    rclone_conf: str,
    tmp_dir: str = DEFAULT_TMP_DIR,
) -> int:
    """依序執行所有下載與搬移任務，並回傳結束代碼（全成功回傳 0，有失敗回傳 1）。"""
    rclone_remote = str(tasks_payload.get("rclone_remote") or "gdrive:MediaDownload").strip()
    tasks = tasks_payload.get("tasks") or []
    if not isinstance(tasks, list) or not tasks:
        emit_event("error", error="tasks.json 未包含任何有效任務")
        return 1

    os.makedirs(tmp_dir, exist_ok=True)
    hls_args = probe_ffmpeg_hls_args()
    succeeded: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []

    for idx, task in enumerate(tasks):
        if not isinstance(task, dict):
            err = f"任務格式無效（index={idx}）"
            failed.append({"index": idx, "title": f"media_{idx}", "error": err})
            emit_event("task_fail", index=idx, title=f"media_{idx}", error=err)
            continue

        raw_title = str(task.get("title") or f"media_{idx}")
        ext = str(task.get("ext") or "mp4").lstrip(".").lower() or "mp4"
        safe_title = sanitize_filename(raw_title, fallback=f"media_{idx}")
        filename = f"{safe_title}.{ext}"
        local_file = os.path.join(tmp_dir, filename)

        emit_event("task_start", index=idx, title=raw_title, filename=filename, ext=ext)

        ok, err_msg, size_bytes = _download_with_ffmpeg(task, local_file, hls_args)
        if not ok:
            if os.path.exists(local_file):
                try:
                    os.remove(local_file)
                except OSError:
                    pass
            record = {"index": idx, "title": raw_title, "filename": filename, "error": err_msg}
            failed.append(record)
            emit_event("task_fail", **record)
            continue

        moved, move_err = upload_with_rclone(local_file, rclone_remote, rclone_conf)
        if not moved:
            if os.path.exists(local_file):
                try:
                    os.remove(local_file)
                except OSError:
                    pass
            record = {
                "index": idx,
                "title": raw_title,
                "filename": filename,
                "error": f"rclone 上傳失敗: {move_err}",
            }
            failed.append(record)
            emit_event("task_fail", **record)
            continue

        remote_target = f"{rclone_remote.rstrip('/')}/{filename}"
        done_record = {
            "index": idx,
            "title": raw_title,
            "filename": filename,
            "remote_path": remote_target,
            "size_bytes": size_bytes,
        }
        succeeded.append(done_record)
        emit_event("task_done", **done_record)

    all_ok = len(failed) == 0 and len(succeeded) == len(tasks)
    emit_event("summary", ok=all_ok, succeeded=succeeded, failed=failed)
    return 0 if all_ok else 1


def main(argv: list[str] | None = None) -> int:
    """遠端下載主程式進入點。"""
    parser = argparse.ArgumentParser(description="Colab 遠端下載與 rclone 搬移執行器")
    parser.add_argument("--tasks", default=DEFAULT_TASKS_PATH, help="任務清單 JSON 路徑")
    parser.add_argument("--rclone-conf", default=DEFAULT_RCLONE_CONF_PATH, help="rclone.conf 路徑")
    parser.add_argument("--tmp-dir", default=DEFAULT_TMP_DIR, help="本地暫存下載目錄")
    args, _ = parser.parse_known_args(argv)

    if not os.path.isfile(args.tasks):
        emit_event("error", error=f"找不到任務檔: {args.tasks}")
        return 1
    if not os.path.isfile(args.rclone_conf):
        emit_event("error", error=f"找不到 rclone 設定檔: {args.rclone_conf}")
        return 1

    ok, tool_err = ensure_tools()
    if not ok:
        emit_event("error", error=tool_err)
        return 1

    try:
        with open(args.tasks, "r", encoding="utf-8") as fh:
            tasks_payload = json.load(fh)
    except Exception as exc:
        emit_event("error", error=f"讀取任務檔失敗: {exc}")
        return 1

    return process_tasks(tasks_payload, args.rclone_conf, tmp_dir=args.tmp_dir)


if __name__ == "__main__":
    sys.exit(main())
