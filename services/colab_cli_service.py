# -*- coding: utf-8 -*-
"""
Google Colab CLI Headless 派發服務
透過官方 `google-colab-cli` (`colab`) 直接從本機開機、上傳任務與最新核心模組、
在 Colab 雲端執行下載並透過 Google Drive API 直存至目標資料夾，完成後自動關機釋放算力。
"""

import atexit
import json
import os
import pwd
import re
import shutil
import subprocess
import tarfile
import tempfile
import threading
import uuid

from core.macos_utils import BASE_DIR

EVENT_PREFIX = "@@COLAB_EVENT@@"

_ACTIVE_SESSIONS_LOCK = threading.Lock()
_ACTIVE_SESSIONS = set()
_ATEXIT_REGISTERED = False


def _register_active_session(session_name):
    global _ATEXIT_REGISTERED
    with _ACTIVE_SESSIONS_LOCK:
        _ACTIVE_SESSIONS.add(session_name)
        if not _ATEXIT_REGISTERED:
            atexit.register(stop_all_active_colab_sessions)
            _ATEXIT_REGISTERED = True


def _unregister_active_session(session_name):
    with _ACTIVE_SESSIONS_LOCK:
        _ACTIVE_SESSIONS.discard(session_name)


def stop_all_active_colab_sessions():
    """在行程結束或異常中斷時，強制關閉所有尚未釋放的 Media Download Colab VM。"""
    with _ACTIVE_SESSIONS_LOCK:
        targets = sorted(_ACTIVE_SESSIONS)
    if not targets:
        return []
    colab_bin = find_colab_bin()
    if not colab_bin:
        return []
    stopped = []
    for sname in targets:
        try:
            res = subprocess.run(
                [colab_bin, "stop", "-s", sname],
                capture_output=True,
                text=True,
                timeout=60,
                env=_colab_env(),
            )
            if res.returncode == 0:
                stopped.append(sname)
        except Exception:
            pass
        finally:
            with _ACTIVE_SESSIONS_LOCK:
                _ACTIVE_SESSIONS.discard(sname)
    return stopped


def _real_home():
    """取得系統真實使用者家目錄（避免啟動環境覆寫 HOME 導致 macOS Keychain 讀取不到 Colab OAuth Token）。"""
    try:
        return pwd.getpwuid(os.getuid()).pw_dir
    except Exception:
        return os.path.expanduser("~")


def _colab_env():
    env = os.environ.copy()
    env["HOME"] = _real_home()
    return env


def find_colab_bin():
    """尋找本機安裝的 `colab` 執行檔路徑（相容 GUI/venv 啟動時 PATH 缺少 ~/.local/bin 的情境）。"""
    found = shutil.which("colab")
    if found:
        return found
    candidates = [
        os.path.join(_real_home(), ".local/bin/colab"),
        "/opt/homebrew/bin/colab",
        "/usr/local/bin/colab",
    ]
    for path in candidates:
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


def is_colab_cli_available():
    """檢查本機是否已安裝 google-colab-cli。"""
    return find_colab_bin() is not None


def get_colab_usage(timeout=20):
    """查詢目前授權帳號的 Colab Compute Units 餘額與使用率。"""
    colab_bin = find_colab_bin()
    if not colab_bin:
        return {"ok": False, "error": "未安裝 google-colab-cli"}
    try:
        proc = subprocess.run(
            [colab_bin, "usage"],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=_colab_env(),
        )
        out = (proc.stdout or "") + "\n" + (proc.stderr or "")
        if proc.returncode != 0:
            return {"ok": False, "error": out.strip() or f"exit code {proc.returncode}"}

        balance = None
        rate = None
        active = 0
        m_bal = re.search(r"Current balance:\s*([\d.]+)", out)
        if m_bal:
            balance = float(m_bal.group(1))
        m_rate = re.search(r"Usage rate:\s*([\d.]+)/hr", out)
        if m_rate:
            rate = float(m_rate.group(1))
        m_act = re.search(r"Active assignments:\s*(\d+)", out)
        if m_act:
            active = int(m_act.group(1))

        return {
            "ok": True,
            "balance": balance,
            "rate": rate,
            "active_assignments": active,
            "raw": out.strip(),
        }
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "查詢超時（可能需要先在終端機執行 colab usage 完成 OAuth 授權）"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _build_code_bundle(tar_path):
    """將本機最新的 core_downloader.py、core/ 與 parsers/ 打包成 tar.gz。"""
    include_items = ["core_downloader.py", "core", "parsers"]

    def _filter(tarinfo):
        if "__pycache__" in tarinfo.name or tarinfo.name.endswith(".pyc"):
            return None
        return tarinfo

    with tarfile.open(tar_path, "w:gz") as tar:
        for rel in include_items:
            full = os.path.join(BASE_DIR, rel)
            if os.path.exists(full):
                tar.add(full, arcname=rel, filter=_filter)


_REMOTE_RUNNER_CODE = r'''# -*- coding: utf-8 -*-
import concurrent.futures
import importlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import traceback
import types
import urllib.request

EVENT_PREFIX = "@@COLAB_EVENT@@"


def emit(event_type, **kwargs):
    payload = {"type": event_type, **kwargs}
    print(EVENT_PREFIX + json.dumps(payload, ensure_ascii=False), flush=True)


def get_public_ip():
    """查詢目前 Colab VM 的對外 IP 位址。"""
    for endpoint in ("https://api.ipify.org", "https://ifconfig.me/ip", "https://icanhazip.com"):
        try:
            req = urllib.request.Request(endpoint, headers={"User-Agent": "curl/8.0"})
            with urllib.request.urlopen(req, timeout=4) as resp:
                ip = resp.read().decode("utf-8", errors="ignore").strip()
                if ip:
                    return ip
        except Exception:
            continue
    return "unknown"


def preflight_check(items, only_audio=False):
    """對首筆 m3u8 項目與其備援線路進行並發連通性探測，偵測 Colab VM IP 是否遭來源 CDN 封鎖。"""
    if only_audio or not items:
        return True, ""
    first_url = items[0].get("url") or ""
    if "m3u8" not in first_url.lower():
        return True, ""

    raw_cands = [first_url] + list(items[0].get("backup_urls") or [])
    cands = []
    seen = set()
    for u in raw_cands:
        if u and isinstance(u, str) and u not in seen:
            seen.add(u)
            cands.append(u)
    if not cands:
        return True, ""

    hdrs = dict(items[0].get("headers") or {})
    hdrs_no_ref = {k: v for k, v in hdrs.items() if k.lower() not in ("referer", "origin")}

    def _is_m3u8(resp):
        if getattr(resp, "status_code", None) != 200:
            return False
        txt = (getattr(resp, "text", None) or "")[:200]
        return "#EXTM3U" in txt or "#EXT-X-" in txt

    def _probe(u):
        last_err = None
        try:
            from curl_cffi import requests as cf_req

            r = cf_req.get(u, headers=hdrs, impersonate="chrome124", timeout=8)
            if _is_m3u8(r):
                return (u, True, r.status_code, "ok")
            if r.status_code == 403 and hdrs_no_ref != hdrs:
                r2 = cf_req.get(u, headers=hdrs_no_ref, impersonate="chrome124", timeout=8)
                if _is_m3u8(r2):
                    return (u, True, r2.status_code, "ok")
                return (u, False, r2.status_code, f"HTTP {r2.status_code}")
            return (u, False, r.status_code, f"HTTP {r.status_code}")
        except Exception as e:
            last_err = str(e)

        try:
            import requests

            r = requests.get(u, headers=hdrs, timeout=8)
            if _is_m3u8(r):
                return (u, True, r.status_code, "ok")
            if r.status_code == 403 and hdrs_no_ref != hdrs:
                r2 = requests.get(u, headers=hdrs_no_ref, timeout=8)
                if _is_m3u8(r2):
                    return (u, True, r2.status_code, "ok")
                return (u, False, r2.status_code, f"HTTP {r2.status_code}")
            return (u, False, r.status_code, f"HTTP {r.status_code}")
        except Exception as e2:
            return (u, False, None, f"err: {last_err or e2}")

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(cands))) as executor:
        results = list(executor.map(_probe, cands))

    diag = "; ".join(f"{u}: {msg}" for u, _, _, msg in results)
    if any(ok_flag for _, ok_flag, _, _ in results):
        return True, diag
    all_blocked = all(status in (403, 404) for _, _, status, _ in results)
    return (not all_blocked), diag


def install_deps():
    needed = [
        ("yt_dlp", "yt-dlp"),
        ("curl_cffi", "curl_cffi"),
        ("bs4", "beautifulsoup4"),
        ("googleapiclient", "google-api-python-client"),
        ("google.oauth2", "google-auth"),
        ("google_auth_oauthlib", "google-auth-oauthlib"),
    ]
    missing = []
    for mod, pkg in needed:
        try:
            __import__(mod)
        except ImportError:
            missing.append(pkg)
    if missing:
        emit("status", current_item="安裝雲端依賴套件...", pct=0.02, log=f"安裝: {', '.join(missing)}")
        uv_bin = shutil.which("uv")
        if uv_bin:
            cmd = [uv_bin, "pip", "install", "--system", "-q"] + missing
        else:
            cmd = [sys.executable, "-m", "pip", "install", "-q"] + missing
        subprocess.run(cmd, check=True)


def setup_dummy_ramdisk():
    if "ramdisk_manager" not in sys.modules:
        _dummy = types.ModuleType("ramdisk_manager")
        _dummy.is_ramdisk_mounted = lambda: False
        _dummy.get_scratch_dir = lambda min_free_bytes=0: tempfile.gettempdir()
        _dummy.get_ramdisk_usage = lambda: (0, 0, 0, 0)
        _dummy.clean_scratch_files = lambda *a, **kw: None
        _dummy.clean_all_ramdisk_files = lambda: 0
        _dummy.MOUNT_POINT = "/Volumes/MediaRAMDisk"
        sys.modules["ramdisk_manager"] = _dummy


def build_drive_service(token_path):
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    creds = Credentials.from_authorized_user_file(token_path)
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())
    return build("drive", "v3", credentials=creds, cache_discovery=False)


def ensure_drive_folder(service, target_folder_id, save_folder):
    if target_folder_id:
        return target_folder_id
    folder_name = (save_folder or "Download").strip("/").split("/")[-1] or "Download"
    q = f"name = '{folder_name}' and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
    res = service.files().list(q=q, spaces="drive", fields="files(id, name)").execute()
    files = res.get("files", [])
    if files:
        return files[0]["id"]
    meta = {"name": folder_name, "mimeType": "application/vnd.google-apps.folder"}
    created = service.files().create(body=meta, fields="id").execute()
    return created["id"]


def drive_file_exists(service, folder_id, filename):
    safe_name = filename.replace("'", "\\'")
    q = f"name = '{safe_name}' and '{folder_id}' in parents and trashed = false"
    res = service.files().list(q=q, spaces="drive", fields="files(id, name, size)").execute()
    for f in res.get("files", []):
        if int(f.get("size", 0) or 0) > 0:
            return True
    return False


def upload_to_drive(service, folder_id, local_path, filename, on_upload_progress=None):
    from googleapiclient.http import MediaFileUpload

    media = MediaFileUpload(local_path, resumable=True, chunksize=10 * 1024 * 1024)
    meta = {"name": filename, "parents": [folder_id]}
    req = service.files().create(body=meta, media_body=media, fields="id, name")
    response = None
    while response is None:
        status, response = req.next_chunk()
        if status and on_upload_progress:
            on_upload_progress(status.progress())
    return response


def main():
    os.chdir("/content")
    if "/content" not in sys.path:
        sys.path.insert(0, "/content")

    bundle_path = "/content/media_dl_pkg.tar.gz"
    if os.path.exists(bundle_path):
        with tarfile.open(bundle_path, "r:gz") as tar:
            tar.extractall("/content")

    install_deps()
    setup_dummy_ramdisk()

    os.environ["MEDIA_DL_SKIP_COLAB_SYNC"] = "1"
    for _mod_name in list(sys.modules.keys()):
        if (
            _mod_name == "core_downloader"
            or _mod_name == "core"
            or _mod_name.startswith("core.")
            or _mod_name == "parsers"
            or _mod_name.startswith("parsers.")
        ):
            sys.modules.pop(_mod_name, None)
    importlib.invalidate_caches()

    import core_downloader as cd

    with open("/content/task_payload.json", "r", encoding="utf-8") as f:
        task = json.load(f)

    urls = task.get("urls", [])
    save_folder = task.get("save_folder", "Download")
    target_folder_id = task.get("target_folder_id")
    only_audio = bool(task.get("only_audio", False))
    cookies = task.get("cookies") or {}
    resolved_map = task.get("resolved_map") or {}
    skip_duplicates = bool(task.get("skip_duplicates", True))
    pref_quality = task.get("pref_quality", "auto")

    token_path = "/content/gdrive_token.json"
    if not os.path.exists(token_path):
        emit("failed", log="缺少 gdrive_token.json，無法直傳 Google Drive", error="Missing /content/gdrive_token.json")
        sys.exit(1)

    drive_service = build_drive_service(token_path)
    folder_id = ensure_drive_folder(drive_service, target_folder_id, save_folder)

    work_dir = "/content/media_dl_work"
    os.makedirs(work_dir, exist_ok=True)

    vm_ip = get_public_ip()
    emit("log", log=f"🌐 Colab VM 外網 IP: {vm_ip}")

    success_files = []
    failed_items = []
    total_urls = max(len(urls), 1)

    for idx, raw_url in enumerate(urls, 1):
        url = cd.normalize_input_url(raw_url)
        emit("status", current_item=f"[{idx}/{total_urls}] 準備下載...", pct=(idx - 1) / total_urls, log=f"處理 {url}")

        items = None
        for ck in [raw_url, url, raw_url.rstrip("/"), raw_url.rstrip("/") + "/", url.rstrip("/"), url.rstrip("/") + "/"]:
            if ck in resolved_map:
                items = resolved_map[ck]
                break

        if not items:
            try:
                items = cd.get_media_items(url, cookies=cookies, pref_quality=pref_quality)
            except Exception as e:
                failed_items.append({"url": url, "error": str(e)})
                emit("log", log=f"❌ 解析失敗: {url} ({e})")
                continue

        if not items:
            failed_items.append({"url": url, "error": "找不到影片串流來源"})
            emit("log", log=f"❌ 找不到影片串流來源: {url}")
            continue

        if idx == 1:
            ok, diag = preflight_check(items, only_audio=only_audio)
            if not ok:
                emit(
                    "ip_blocked",
                    vm_ip=vm_ip,
                    log=f"Colab VM ({vm_ip}) 遭來源 CDN 封鎖（全部線路回傳 403/404）",
                    error=diag,
                )
                sys.exit(2)

        for item in items:
            title = item.get("title", "video")
            clean_title = re.sub(r'[\/\\:\*\?"<>\|]', "_", title).strip()
            ext = "mp3" if only_audio else item.get("ext", "mp4")
            filename = f"{clean_title}.{ext}"
            local_temp_path = os.path.join(work_dir, filename)

            if skip_duplicates and drive_file_exists(drive_service, folder_id, filename):
                success_files.append(filename)
                emit("status", current_item=filename, pct=idx / total_urls, log=f"⏭️ 雲端已存在，跳過: {filename}")
                continue

            if os.path.exists(local_temp_path):
                try:
                    os.remove(local_temp_path)
                except Exception:
                    pass

            def _prog(pct, cur_dur, tot_dur, speed_mb, speed_x):
                overall = ((idx - 1) + min(max(pct, 0.0), 1.0) * 0.85) / total_urls
                emit(
                    "status",
                    current_item=filename,
                    pct=overall,
                    speed_mb=speed_mb,
                    log=f"下載中 {int(pct * 100)}% ({speed_mb:.2f} MB/s)",
                )

            def _status_cb(msg):
                emit(
                    "status",
                    current_item=filename,
                    pct=((idx - 1) + 0.01) / total_urls,
                    log=msg,
                )

            res_path = None
            try:
                res_path = cd.download_media_to_path(
                    item,
                    out_path=local_temp_path,
                    force_audio=only_audio,
                    cookies=cookies,
                    progress_cb=_prog,
                    status_cb=_status_cb,
                    scratch_dir=work_dir,
                    pref_quality=pref_quality,
                )

                if not res_path or not os.path.exists(res_path) or os.path.getsize(res_path) == 0:
                    failed_items.append({"url": url, "title": filename, "error": "下載後檔案不存在或大小為 0"})
                    emit("log", log=f"❌ 下載失敗: {filename} (檔案為空)")
                    continue

                def _up_prog(up_pct):
                    overall = ((idx - 1) + 0.85 + min(max(up_pct, 0.0), 1.0) * 0.15) / total_urls
                    emit("status", current_item=filename, pct=overall, log=f"☁️ 直傳 Google Drive {int(up_pct * 100)}%")

                emit("status", current_item=filename, pct=((idx - 1) + 0.85) / total_urls, log=f"☁️ 正在直傳 Google Drive: {filename}")
                upload_to_drive(drive_service, folder_id, res_path, filename, on_upload_progress=_up_prog)
                success_files.append(filename)
                emit("status", current_item=filename, pct=idx / total_urls, log=f"✅ 已直存雲端: {filename}")
            except Exception as e:
                failed_items.append({"url": url, "title": filename, "error": traceback.format_exc()})
                emit("log", log=f"❌ 處理例外: {filename} ({e})")
            finally:
                for p in {local_temp_path, res_path}:
                    if p and os.path.exists(p):
                        try:
                            os.remove(p)
                        except Exception:
                            pass

    if failed_items and not success_files:
        emit("failed", log=f"全部 {len(failed_items)} 個項目失敗", error=json.dumps(failed_items, ensure_ascii=False, indent=2))
        sys.exit(1)

    emit(
        "completed",
        success_files=success_files,
        failed_items=failed_items,
        log=f"完成 {len(success_files)} 個檔案" + (f"，失敗 {len(failed_items)} 個" if failed_items else ""),
    )


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as _exc:
        emit("failed", log=f"Colab 雲端執行失敗: {_exc}", error=traceback.format_exc())
        sys.exit(1)
'''


def run_media_task_via_colab_cli(
    urls,
    resolved_map,
    save_folder="Download",
    target_folder_id=None,
    only_audio=False,
    cookies=None,
    token_path=None,
    skip_duplicates=True,
    pref_quality="auto",
    gpu=None,
    on_progress=None,
    on_log=None,
    max_ip_retries=3,
):
    """
    透過 `google-colab-cli` 建立臨時 Colab VM、執行下載並直傳 Google Drive，最後保證釋放 VM。
    若偵測到 Colab VM IP 遭來源 CDN 封鎖，會自動釋放並換機重抽新 IP 重試（最多 max_ip_retries 次）。
    回傳 dict: {"status": "completed"|"failed", "success_files": [...], "failed_items": [...], "log": str, "error": str, "blocked_by_ip": bool, "tried_ips": [...]}
    """
    tried_ips = []
    max_retries = max(0, min(int(max_ip_retries or 0), 5))

    colab_bin = find_colab_bin()
    if not colab_bin:
        return {
            "status": "failed",
            "log": "找不到 colab CLI",
            "error": "請先執行 `uv tool install google-colab-cli`",
            "blocked_by_ip": False,
            "tried_ips": tried_ips,
        }

    if not token_path or not os.path.exists(token_path):
        return {
            "status": "failed",
            "log": "缺少 Google Drive 授權 Token",
            "error": "請先在上方完成 Google Drive 授權登入，才能讓 Colab VM 直存檔案。",
            "blocked_by_ip": False,
            "tried_ips": tried_ips,
        }

    tmp_dir = tempfile.mkdtemp(prefix="colab_cli_media_")

    def _emit_log(msg):
        if on_log:
            on_log(msg)

    def _emit_prog(item, pct, speed_mb=0.0, log=""):
        if on_progress:
            on_progress(item, pct, speed_mb, log)

    try:
        # 1. 準備打包檔與 payload（跨重試共用）
        _emit_prog("打包本機核心引擎...", 0.01, 0.0, "正在打包 core_downloader 與任務清單")
        bundle_path = os.path.join(tmp_dir, "media_dl_pkg.tar.gz")
        _build_code_bundle(bundle_path)

        payload_path = os.path.join(tmp_dir, "task_payload.json")
        with open(payload_path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "urls": urls,
                    "resolved_map": resolved_map or {},
                    "save_folder": save_folder,
                    "target_folder_id": target_folder_id,
                    "only_audio": only_audio,
                    "cookies": cookies or {},
                    "skip_duplicates": skip_duplicates,
                    "pref_quality": pref_quality,
                },
                f,
                ensure_ascii=False,
            )

        runner_path = os.path.join(tmp_dir, "colab_cli_runner.py")
        with open(runner_path, "w", encoding="utf-8") as f:
            f.write(_REMOTE_RUNNER_CODE)

        for attempt in range(max_retries + 1):
            session_name = f"media_dl_{uuid.uuid4().hex[:6]}"
            session_created = False
            ip_blocked_ev = None
            final_result = None
            ret_code = None
            raw_logs = []

            try:
                # 2. 開啟 Colab Session
                new_cmd = [colab_bin, "new", "-s", session_name]
                if gpu:
                    new_cmd.extend(["--gpu", gpu])
                _emit_prog(f"啟動 Colab 雲端主機 ({session_name})...", 0.03, 0.0, f"執行: {' '.join(new_cmd)}")
                _register_active_session(session_name)
                try:
                    res_new = subprocess.run(new_cmd, capture_output=True, text=True, timeout=180, env=_colab_env())
                except subprocess.TimeoutExpired:
                    try:
                        subprocess.run(
                            [colab_bin, "stop", "-s", session_name],
                            capture_output=True,
                            text=True,
                            timeout=30,
                            env=_colab_env(),
                        )
                    except Exception:
                        pass
                    return {
                        "status": "failed",
                        "log": "啟動 Colab VM 超時",
                        "error": "執行 `colab new` 超過 180 秒未回應",
                        "blocked_by_ip": False,
                        "tried_ips": tried_ips,
                    }
                except BaseException:
                    try:
                        subprocess.run(
                            [colab_bin, "stop", "-s", session_name],
                            capture_output=True,
                            text=True,
                            timeout=30,
                            env=_colab_env(),
                        )
                    except Exception:
                        pass
                    raise
                if res_new.returncode != 0:
                    err_msg = (res_new.stderr or res_new.stdout or "").strip()
                    return {
                        "status": "failed",
                        "log": "啟動 Colab VM 失敗",
                        "error": err_msg,
                        "blocked_by_ip": False,
                        "tried_ips": tried_ips,
                    }
                session_created = True

                # 3. 上傳程式包、任務設定與 Drive Token
                _emit_prog("上傳任務與授權至 Colab VM...", 0.05, 0.0, "同步 core_downloader 與設定檔")
                for local_f, remote_f in [
                    (bundle_path, "/content/media_dl_pkg.tar.gz"),
                    (payload_path, "/content/task_payload.json"),
                    (token_path, "/content/gdrive_token.json"),
                ]:
                    try:
                        res_up = subprocess.run(
                            [colab_bin, "upload", "-s", session_name, local_f, remote_f],
                            capture_output=True,
                            text=True,
                            timeout=120,
                            env=_colab_env(),
                        )
                    except subprocess.TimeoutExpired:
                        return {
                            "status": "failed",
                            "log": f"上傳 {os.path.basename(local_f)} 超時",
                            "error": "執行 `colab upload` 超過 120 秒未回應",
                            "blocked_by_ip": False,
                            "tried_ips": tried_ips,
                        }
                    if res_up.returncode != 0:
                        err_msg = (res_up.stderr or res_up.stdout or "").strip()
                        return {
                            "status": "failed",
                            "log": f"上傳 {os.path.basename(local_f)} 失敗",
                            "error": err_msg,
                            "blocked_by_ip": False,
                            "tried_ips": tried_ips,
                        }

                # 4. 遠端執行並即時串流進度
                _emit_prog("Colab VM 開始執行下載任務...", 0.08, 0.0, "遠端執行中")
                proc = subprocess.Popen(
                    [colab_bin, "exec", "-s", session_name, "--timeout", "1800", "-f", runner_path],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    bufsize=1,
                    env=_colab_env(),
                )

                assert proc.stdout is not None
                for line in proc.stdout:
                    line = line.rstrip("\r\n")
                    if line.startswith(EVENT_PREFIX):
                        try:
                            ev = json.loads(line[len(EVENT_PREFIX) :])
                            ev_type = ev.get("type")
                            if ev_type == "status":
                                _emit_prog(
                                    ev.get("current_item", ""),
                                    float(ev.get("pct") or 0.0),
                                    float(ev.get("speed_mb") or 0.0),
                                    ev.get("log", ""),
                                )
                            elif ev_type == "log":
                                _emit_log(ev.get("log", ""))
                            elif ev_type == "ip_blocked":
                                ip_blocked_ev = ev
                                vm_ip = ev.get("vm_ip")
                                if vm_ip:
                                    tried_ips.append(vm_ip)
                                if ev.get("log"):
                                    _emit_log(ev.get("log"))
                            elif ev_type in ("completed", "failed"):
                                final_result = {
                                    "status": ev_type,
                                    "success_files": ev.get("success_files", []),
                                    "failed_items": ev.get("failed_items", []),
                                    "log": ev.get("log", ""),
                                    "error": ev.get("error", ""),
                                }
                        except Exception:
                            raw_logs.append(line)
                    else:
                        raw_logs.append(line)
                        if line.strip():
                            _emit_log(line.strip())

                ret_code = proc.wait()
            except Exception as e:
                return {
                    "status": "failed",
                    "log": f"Colab CLI 派發過程發生例外: {e}",
                    "error": str(e),
                    "blocked_by_ip": False,
                    "tried_ips": tried_ips,
                }
            finally:
                if session_created:
                    try:
                        subprocess.run(
                            [colab_bin, "stop", "-s", session_name],
                            capture_output=True,
                            text=True,
                            timeout=60,
                            env=_colab_env(),
                        )
                    except Exception:
                        pass
                _unregister_active_session(session_name)

            if ip_blocked_ev is not None:
                if attempt < max_retries:
                    _emit_prog(
                        f"Colab IP ({ip_blocked_ev.get('vm_ip', 'unknown')}) 被封，換機重抽新 IP ({attempt + 1}/{max_retries})...",
                        0.02,
                        0.0,
                        f"🔄 切換新 Colab VM 重試 ({attempt + 1}/{max_retries})",
                    )
                    continue
                return {
                    "status": "failed",
                    "success_files": [],
                    "failed_items": [],
                    "log": f"Colab 雲端 IP 遭來源 CDN 封鎖（已嘗試 {len(tried_ips)} 次: {', '.join(tried_ips) or 'unknown'}）",
                    "error": ip_blocked_ev.get("error", ""),
                    "blocked_by_ip": True,
                    "tried_ips": tried_ips,
                }

            if final_result is not None:
                final_result["blocked_by_ip"] = False
                final_result["tried_ips"] = tried_ips
                return final_result

            return {
                "status": "failed",
                "log": (
                    f"Colab 遠端執行異常 (exit={ret_code})"
                    if ret_code != 0
                    else "Colab 遠端執行未回傳完成事件（可能發生未預期中斷或例外）"
                ),
                "error": "\n".join(raw_logs[-80:]),
                "blocked_by_ip": False,
                "tried_ips": tried_ips,
            }
    except Exception as e:
        return {
            "status": "failed",
            "log": f"Colab CLI 派發過程發生例外: {e}",
            "error": str(e),
            "blocked_by_ip": False,
            "tried_ips": tried_ips,
        }
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
