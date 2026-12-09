import os
import re
import time
import json
import mimetypes
import threading
import socket
import ssl
import httplib2
import google_auth_httplib2
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload, build_http
from googleapiclient.errors import HttpError
from core.rate_limiter import get_upload_limiter, get_upload_ratelimit_bytes

# 允許的 OAuth 範圍：完整 Drive 檔案管理 (需能瀏覽使用者既有資料夾)
SCOPES = ['https://www.googleapis.com/auth/drive']

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOKEN_FILE = os.path.join(BASE_DIR, "gdrive_token.json")
CREDENTIALS_FILE = os.path.join(BASE_DIR, "credentials.json")
CONFIG_FILE = os.path.join(BASE_DIR, "config.json")

FOLDER_MIME = 'application/vnd.google-apps.folder'
DEFAULT_FOLDER_NAME = "Download"

# 以 token 檔案 mtime 與 generation 為 key 快取 service / 帳號資訊，避免每次 Streamlit rerun 都打 API
if "_cache_lock" not in globals():
    _cache_lock = threading.Lock()
if "_api_lock" not in globals():
    _api_lock = threading.Lock()
if "_thread_local" not in globals():
    _thread_local = threading.local()
if "_cache_generation" not in globals():
    _cache_generation = 0
if "_account_cache" not in globals():
    _account_cache = {"key": None, "email": None}

# ========================================================
# 全域頻寬暫停/恢復事件 (單例持久於模組，免疫 Streamlit Rerun / reload 覆蓋)
# ========================================================
if "_GLOBAL_PAUSE_EVENT" not in globals():
    _GLOBAL_PAUSE_EVENT = threading.Event()
    _GLOBAL_PAUSE_EVENT.set()  # 預設為運行狀態 (未暫停)


def get_pause_event():
    return _GLOBAL_PAUSE_EVENT


def is_work_paused():
    return not _GLOBAL_PAUSE_EVENT.is_set()


def pause_all_work():
    _GLOBAL_PAUSE_EVENT.clear()


def resume_all_work():
    _GLOBAL_PAUSE_EVENT.set()


class GDriveAuthRequired(Exception):
    """尚未授權或 Token 已失效，需使用者重新登入。"""


# ========================================================
# 設定檔 (與 app.py 共用 config.json，採合併寫入)
# ========================================================
def load_config():
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
        except Exception:
            pass
    return {}


def update_config(**kwargs):
    data = load_config()
    data.update(kwargs)
    try:
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception:
        pass
    return data


def get_target_folder():
    """回傳 (folder_id, folder_path_label)。folder_id 為 None 代表使用預設 /Download/。"""
    cfg = load_config()
    return cfg.get("gdrive_folder_id"), cfg.get("gdrive_folder_label") or f"/{DEFAULT_FOLDER_NAME}/"


def set_target_folder(folder_id, label):
    update_config(gdrive_folder_id=folder_id, gdrive_folder_label=label)


# ========================================================
# 授權
# ========================================================
def get_credentials_path():
    if os.path.exists(CREDENTIALS_FILE):
        return CREDENTIALS_FILE
    # 支援 client_secret*.json 命名 (Google Console 預設下載檔名)
    for fn in sorted(os.listdir(BASE_DIR)):
        if fn.startswith("client_secret") and fn.endswith(".json"):
            return os.path.join(BASE_DIR, fn)
    return None


def validate_credentials_json(raw_bytes):
    """驗證上傳的 OAuth 用戶端 JSON 是否為「桌面應用程式」類型。回傳 (ok, msg)。"""
    try:
        data = json.loads(raw_bytes)
    except Exception:
        return False, "不是有效的 JSON 檔案"
    if "installed" in data:
        return True, "OK"
    if "web" in data:
        return False, "這是「網頁應用程式」類型的用戶端，請改建立「電腦版應用程式 (Desktop app)」類型"
    if data.get("type") == "service_account":
        return False, "這是 Service Account 金鑰，不適用；請建立 OAuth 用戶端 ID (電腦版應用程式)"
    return False, "格式不符，缺少 'installed' 欄位"


def _token_key():
    try:
        return os.path.getmtime(TOKEN_FILE)
    except OSError:
        return None


def _load_creds(refresh=True):
    if not os.path.exists(TOKEN_FILE):
        return None
    try:
        creds = Credentials.from_authorized_user_file(TOKEN_FILE, SCOPES)
    except Exception:
        return None
    if creds and creds.expired and creds.refresh_token and refresh:
        try:
            creds.refresh(Request())
            with open(TOKEN_FILE, 'w', encoding='utf-8') as token:
                token.write(creds.to_json())
        except Exception as e:
            err_str = str(e)
            print(f"Token refresh failed: {err_str}")
            if "invalid_grant" in err_str.lower():
                try:
                    if os.path.exists(TOKEN_FILE):
                        os.remove(TOKEN_FILE)
                except Exception:
                    pass
                _account_cache["key"] = None
                _account_cache["email"] = None
            return None
    return creds if creds and creds.valid else None


def is_authenticated():
    """檢查是否已有有效 (或可刷新) 的 Google Drive Token。不發出網路請求。"""
    if not os.path.exists(TOKEN_FILE):
        return False
    try:
        creds = Credentials.from_authorized_user_file(TOKEN_FILE, SCOPES)
        return bool(creds and (creds.valid or (creds.expired and creds.refresh_token)))
    except Exception:
        return False


def run_oauth_flow(timeout_seconds=180):
    """開啟瀏覽器進行 OAuth 授權 (阻塞直到完成或逾時)。"""
    cred_path = get_credentials_path()
    if not cred_path:
        raise FileNotFoundError("找不到 credentials.json，請先完成首次設定。")
    flow = InstalledAppFlow.from_client_secrets_file(cred_path, SCOPES)
    try:
        creds = flow.run_local_server(
            port=0,
            open_browser=True,
            timeout_seconds=timeout_seconds,
            prompt='consent',
            access_type='offline',
            authorization_prompt_message="",
            success_message="✅ Google Drive 授權成功！可關閉此分頁回到 Media Downloader。",
        )
    except AttributeError:
        # 逾時未完成授權時，oauthlib 會對 None 呼叫 .replace() 拋出 AttributeError
        creds = None
    if not creds:
        raise TimeoutError(
            "授權逾時或在 Google 頁面被拒。若 Google 顯示「403 access_denied / 尚未完成 Google 驗證程序」，"
            "請到 https://console.cloud.google.com/auth/audience 將登入的 Gmail 加入「測試使用者」，"
            "或按「發布應用程式」改為正式版後再重試。"
        )
    with open(TOKEN_FILE, 'w', encoding='utf-8') as token:
        token.write(creds.to_json())
    return creds


def invalidate_service_cache():
    """強制清空快取的 Drive service 與帳號資訊，迫使下次調用時重建底層連線與憑證。"""
    global _cache_generation
    with _cache_lock:
        _cache_generation += 1
        _account_cache["key"] = None
        _account_cache["email"] = None


def get_gdrive_service(interactive=False, force_new=False):
    """
    取得 Drive service (採用 Thread-Local 獨立快取，徹底防止多線程共用 OpenSSL 連線造成崩潰)。
    interactive=False 時若未授權直接拋出 GDriveAuthRequired，避免下載途中突然彈出瀏覽器卡住流程。
    force_new=True 時強制忽略記憶體快取，重建全新底層連線與 Drive service。
    """
    key = _token_key()
    service = getattr(_thread_local, "service", None)
    cached_key = getattr(_thread_local, "key", None)
    cached_creds = getattr(_thread_local, "creds", None)
    cached_gen = getattr(_thread_local, "gen", -1)

    if (not force_new and service is not None and cached_key == key
            and cached_gen == _cache_generation and cached_creds is not None and cached_creds.valid):
        return service

    with _cache_lock:
        creds = _load_creds(refresh=True)
        if not creds:
            if not interactive:
                raise GDriveAuthRequired("Google Drive 授權已失效或尚未登入，請重新授權。")
            creds = run_oauth_flow()

    # 每個 Thread 獨立建立，避免多線程共用 OpenSSL 連線造成 libmalloc double-free 崩潰
    # 使用 Google 專屬 build_http 並設定 timeout 為 300 秒（排除 308 重定向，因 Google Resumable Upload 使用 308 Resume Incomplete）
    http_transport = build_http()
    http_transport.timeout = 300
    try:
        http_transport.redirect_codes = http_transport.redirect_codes - {308}
    except AttributeError:
        pass
    authorized_http = google_auth_httplib2.AuthorizedHttp(creds, http=http_transport)
    service = build('drive', 'v3', http=authorized_http, cache_discovery=False)
    _thread_local.service = service
    _thread_local.key = key
    _thread_local.creds = creds
    _thread_local.gen = _cache_generation
    return service


def execute_with_retry(request_factory, max_retries=3, delay=1.0):
    """
    執行 Google Drive API 請求，具備底層 SSL 斷線/連線重置 (如 RECORD_LAYER_FAILURE) 自動刷新快取並重試機制。
    request_factory: 接收 service 物件並回傳 Google API request 的函式 (例如 lambda s: s.files().list(...))。
    全程以 _api_lock 保護，保證單一時刻僅有單一線程與 OpenSSL 網路通訊，杜絕多線程競爭導致之 C 擴充套件記憶體衝突。
    """
    last_err = None
    with _api_lock:
        for attempt in range(max_retries):
            try:
                service = get_gdrive_service(force_new=(attempt > 0))
                request = request_factory(service)
                return request.execute(num_retries=2)
            except GDriveAuthRequired:
                raise
            except Exception as e:
                last_err = e
                err_str = str(e).lower()
                is_ssl_or_conn = any(kw in err_str for kw in [
                    "ssl", "record_layer_failure", "connectionreset", "brokenpipe",
                    "remotedisconnected", "timeout", "bad handshake", "token", "closed"
                ]) or isinstance(e, (ssl.SSLError, OSError, ConnectionError))

                if is_ssl_or_conn and attempt < max_retries - 1:
                    invalidate_service_cache()
                    time.sleep(delay * (attempt + 1))
                    continue
                raise
        raise last_err


def get_connected_account_email():
    """取得當前已授權的 Google 帳號 Email (依 token 快取)。"""
    key = _token_key()
    if key is not None and _account_cache["key"] == key and _account_cache["email"]:
        return _account_cache["email"]
    try:
        about = execute_with_retry(lambda s: s.about().get(fields="user(displayName,emailAddress)"))
        user = about.get('user', {})
        email = user.get('emailAddress') or user.get('displayName') or "已連接"
        _account_cache["key"] = _token_key()
        _account_cache["email"] = email
        return email
    except Exception:
        return None


def revoke_gdrive_auth():
    """登出：嘗試撤銷遠端 Token 並刪除本地 Token。"""
    try:
        creds = _load_creds(refresh=False)
        if creds and creds.token:
            import requests
            requests.post(
                "https://oauth2.googleapis.com/revoke",
                params={"token": creds.refresh_token or creds.token},
                headers={"content-type": "application/x-www-form-urlencoded"},
                timeout=5,
            )
    except Exception:
        pass
    invalidate_service_cache()
    if os.path.exists(TOKEN_FILE):
        try:
            os.remove(TOKEN_FILE)
            return True
        except Exception:
            pass
    return False


# ========================================================
# 資料夾操作
# ========================================================
def _q_escape(s):
    return s.replace("\\", "\\\\").replace("'", "\\'")


def parse_folder_input(text):
    """從 Drive 資料夾網址或純 ID 解析出 folder ID。"""
    text = (text or "").strip()
    if not text:
        return None
    m = re.search(r"/folders/([a-zA-Z0-9_-]{10,})", text)
    if m:
        return m.group(1)
    m = re.search(r"[?&]id=([a-zA-Z0-9_-]{10,})", text)
    if m:
        return m.group(1)
    if re.fullmatch(r"[a-zA-Z0-9_-]{10,}", text):
        return text
    return None


def list_subfolders(parent_id="root"):
    q = f"'{_q_escape(parent_id)}' in parents and mimeType = '{FOLDER_MIME}' and trashed = false"
    folders, page_token = [], None
    while True:
        resp = execute_with_retry(lambda s: s.files().list(
            q=q, spaces='drive', fields='nextPageToken, files(id, name)',
            orderBy='name', pageSize=200, pageToken=page_token,
            supportsAllDrives=True, includeItemsFromAllDrives=True,
        ))
        folders.extend(resp.get('files', []))
        page_token = resp.get('nextPageToken')
        if not page_token:
            break
    return folders


def get_folder_meta(folder_id):
    """回傳 {'id','name','webViewLink'}；若不是資料夾或無權限則拋例外。"""
    meta = execute_with_retry(lambda s: s.files().get(
        fileId=folder_id, fields='id, name, mimeType, webViewLink, trashed',
        supportsAllDrives=True,
    ))
    if meta.get('mimeType') != FOLDER_MIME:
        raise ValueError("此 ID 不是資料夾")
    if meta.get('trashed'):
        raise ValueError("此資料夾已在垃圾桶中")
    return meta


def get_folder_path_label(folder_id):
    """組出 /A/B/C/ 形式的路徑文字 (最多往上 8 層)。"""
    parts, cur = [], folder_id
    for _ in range(8):
        meta = execute_with_retry(lambda s: s.files().get(
            fileId=cur, fields='id, name, parents', supportsAllDrives=True
        ))
        parents = meta.get('parents') or []
        if not parents:
            # 抵達「我的雲端硬碟」根目錄 (根目錄本身名稱為 My Drive)，不加入路徑
            break
        parts.append(meta.get('name', ''))
        cur = parents[0]
    return "/" + "/".join(reversed(parts)) + "/" if parts else "/"


def create_folder(name, parent_id="root"):
    meta = {'name': name, 'mimeType': FOLDER_MIME, 'parents': [parent_id]}
    return execute_with_retry(lambda s: s.files().create(
        body=meta, fields='id, name, webViewLink', supportsAllDrives=True
    ))


def get_or_create_download_folder(service=None, folder_name=DEFAULT_FOLDER_NAME):
    """在「我的雲端硬碟」根目錄搜尋指定資料夾，不存在時自動建立。"""
    q = (f"name = '{_q_escape(folder_name)}' and mimeType = '{FOLDER_MIME}' "
         f"and 'root' in parents and trashed = false")
    if service is not None:
        try:
            files = service.files().list(q=q, spaces='drive', fields='files(id, name)').execute().get('files', [])
        except Exception:
            files = execute_with_retry(lambda s: s.files().list(q=q, spaces='drive', fields='files(id, name)')).get('files', [])
    else:
        files = execute_with_retry(lambda s: s.files().list(q=q, spaces='drive', fields='files(id, name)')).get('files', [])
    if files:
        return files[0]['id']
    return create_folder(folder_name, "root")['id']


def resolve_target_folder_id():
    """取得實際上傳的目標資料夾 ID；若設定的資料夾已失效則退回預設 /Download/。"""
    folder_id, _ = get_target_folder()
    if folder_id:
        try:
            get_folder_meta(folder_id)
            return folder_id
        except Exception:
            set_target_folder(None, f"/{DEFAULT_FOLDER_NAME}/")
    return get_or_create_download_folder()


def get_folder_link(folder_id):
    return f"https://drive.google.com/drive/folders/{folder_id}"


def find_existing_file(filename, folder_id):
    """在目標資料夾中尋找同名檔案，回傳檔案資訊或 None (支援精確檔名與番號智慧查詢)。"""
    q = f"name = '{_q_escape(filename)}' and '{_q_escape(folder_id)}' in parents and trashed = false"
    res = execute_with_retry(lambda s: s.files().list(
        q=q, spaces='drive', fields='files(id, name, size, webViewLink)', pageSize=1,
        supportsAllDrives=True, includeItemsFromAllDrives=True,
    ))
    files = res.get('files', [])
    if files:
        return files[0]

    # 番號前綴智慧備援比對 (例如 IPZZ-850, CAWD-676)
    code_m = re.search(r'([A-Za-z0-9]{2,10}-\d{2,6})', filename, re.IGNORECASE)
    if code_m:
        code = code_m.group(1).upper()
        q_code = f"name contains '{_q_escape(code)}' and '{_q_escape(folder_id)}' in parents and trashed = false"
        res_code = execute_with_retry(lambda s: s.files().list(
            q=q_code, spaces='drive', fields='files(id, name, size, webViewLink)', pageSize=5,
            supportsAllDrives=True, includeItemsFromAllDrives=True,
        ))
        for f in res_code.get('files', []):
            try:
                # 確保為正常成品影片檔案 (大於 50MB)
                if int(f.get('size', 0)) > 50 * 1024 * 1024:
                    return f
            except Exception:
                pass
    return None


# ========================================================
# 上傳
# ========================================================
def upload_file_directly_to_gdrive(file_path, original_filename=None, progress_callback=None,
                                   folder_id=None, skip_if_exists=False, pause_event=None,
                                   cancel_event=None):
    """
    將檔案以動態分塊、可續傳方式上傳至 Google Drive 目標資料夾。
    支援 pause_event 暫停機制與 cancel_event 中斷機制。
    回傳 dict：雲端檔案資訊，另含 'skipped' (bool)、'cancelled' (bool) 與 'folder_id'。
    """
    service = get_gdrive_service()
    folder_id = folder_id or resolve_target_folder_id()

    filename = original_filename or os.path.basename(file_path)

    if skip_if_exists:
        existing = find_existing_file(filename, folder_id)
        if existing:
            existing['skipped'] = True
            existing['folder_id'] = folder_id
            return existing

    mime_type, _ = mimetypes.guess_type(filename)
    if not mime_type:
        mime_type = 'application/octet-stream'

    file_metadata = {'name': filename, 'parents': [folder_id]}

    file_size = os.path.getsize(file_path) if os.path.exists(file_path) else 0

    # 依檔案大小動態決定最優分塊 (皆為 256KB 整數倍)，顯著降低 HTTP 往返延遲並提升傳輸效能
    # 若開啟上傳限速，改用 1MB (256KB 的倍數) 避免單次 chunk 過大造成瞬間爆衝
    if get_upload_ratelimit_bytes() is not None:
        chunk_size = 1 * 1024 * 1024   # 1MB
    elif file_size > 200 * 1024 * 1024:
        chunk_size = 32 * 1024 * 1024  # 32MB
    elif file_size > 50 * 1024 * 1024:
        chunk_size = 16 * 1024 * 1024  # 16MB
    elif file_size > 15 * 1024 * 1024:
        chunk_size = 8 * 1024 * 1024   # 8MB
    else:
        chunk_size = 4 * 1024 * 1024   # 4MB

    media = MediaFileUpload(file_path, mimetype=mime_type, chunksize=chunk_size, resumable=True)
    request = service.files().create(
        body=file_metadata, media_body=media,
        fields='id, name, webViewLink, size', supportsAllDrives=True,
    )

    response = None
    start_time = time.time()
    prev_uploaded = 0

    max_chunk_retries = 6
    consecutive_errors = 0

    while response is None:
        if cancel_event and cancel_event.is_set():
            return {'skipped': True, 'cancelled': True, 'folder_id': folder_id}
        if pause_event:
            while not pause_event.is_set():
                if cancel_event and cancel_event.is_set():
                    return {'skipped': True, 'cancelled': True, 'folder_id': folder_id}
                time.sleep(0.2)
        if cancel_event and cancel_event.is_set():
            return {'skipped': True, 'cancelled': True, 'folder_id': folder_id}
        try:
            # num_retries=2 處理短暫 HTTP 狀態重試
            status, response = request.next_chunk(num_retries=2)
            consecutive_errors = 0  # 傳輸成功一個 chunk，重置錯誤計數
        except (TimeoutError, socket.timeout, ssl.SSLError, OSError, ConnectionError, httplib2.HttpLib2Error) as net_err:
            if cancel_event and cancel_event.is_set():
                return {'skipped': True, 'cancelled': True, 'folder_id': folder_id}
            consecutive_errors += 1
            if consecutive_errors > max_chunk_retries:
                raise TimeoutError(f"Google Drive 上傳逾時中斷，連續重試 {max_chunk_retries} 次依然失敗：{net_err}") from net_err
            # 發生 socket / ssl 逾時後，googleapiclient 會自動將 request._in_error_state 設為 True
            # 下次呼叫 next_chunk 時 SDK 會發送空 PUT 查詢伺服器已接收的 Range 並自動無縫斷點續傳
            backoff_sec = min(30, 2 ** (consecutive_errors - 1))
            time.sleep(backoff_sec)
            continue
        except HttpError as http_err:
            if http_err.resp.status in [429, 500, 502, 503, 504] and consecutive_errors < max_chunk_retries:
                consecutive_errors += 1
                backoff_sec = min(30, 2 ** (consecutive_errors - 1))
                time.sleep(backoff_sec)
                continue
            raise

        if cancel_event and cancel_event.is_set():
            return {'skipped': True, 'cancelled': True, 'folder_id': folder_id}

        # 計算本次 chunk 實際新增的已上傳位元組數並進行令牌桶節流
        if status is not None:
            curr_uploaded = getattr(status, "resumable_progress", None)
            if curr_uploaded is None:
                curr_uploaded = int(status.progress() * file_size)
        elif response is not None:
            curr_uploaded = file_size
        else:
            curr_uploaded = prev_uploaded

        delta_bytes = max(0, int(curr_uploaded) - prev_uploaded)
        prev_uploaded = max(prev_uploaded, int(curr_uploaded))

        if delta_bytes > 0 and get_upload_ratelimit_bytes() is not None:
            get_upload_limiter().acquire(delta_bytes)

        if status and progress_callback:
            progress_pct = status.progress()
            uploaded_bytes = int(progress_pct * file_size)
            elapsed = max(0.1, time.time() - start_time)
            speed_mb = (uploaded_bytes / 1024 / 1024) / elapsed
            remaining_bytes = max(0, file_size - uploaded_bytes)
            speed_bytes_sec = uploaded_bytes / elapsed if elapsed > 0 else 0
            eta_sec = int(remaining_bytes / speed_bytes_sec) if speed_bytes_sec > 0 else 0
            try:
                progress_callback(progress_pct, uploaded_bytes, file_size, speed_mb, eta_sec)
            except TypeError:
                progress_callback(progress_pct, uploaded_bytes, file_size, speed_mb)

    if progress_callback:
        try:
            progress_callback(1.0, file_size, file_size, 0.0, 0)
        except TypeError:
            progress_callback(1.0, file_size, file_size, 0.0)

    response['skipped'] = False
    response['folder_id'] = folder_id
    return response


# ========================================================
# 背景非同步上傳任務管理（單例持久化，免疫 Streamlit Rerun 清空）
# ========================================================
class GDriveBackgroundUploadTask:
    """非同步 Google Drive 背景上傳任務，讓前台即時互動（儲存本地、立即觀看）與雲端上傳並行執行，互不干擾。"""
    def __init__(self, file_path, filename, folder_id, skip_if_exists=False, pause_event=None):
        self.file_path = file_path
        self.filename = filename
        self.folder_id = folder_id
        self.skip_if_exists = skip_if_exists
        self.pause_event = pause_event or _GLOBAL_PAUSE_EVENT
        self.cancel_event = threading.Event()
        self.progress = 0.0
        self.uploaded_bytes = 0
        self.file_size = os.path.getsize(file_path) if os.path.exists(file_path) else 0
        self.speed_mb = 0.0
        self.eta_sec = 0
        self.status = "uploading"  # uploading, success, skipped, cancelled, failed
        self.res = None
        self.error = None
        self.thread = None

    def cancel(self):
        """發送中斷訊號，立即停止 Google Drive 上傳。"""
        self.status = "cancelled"
        self.cancel_event.set()

    def start(self):
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        try:
            def _cb(pct, cur, tot, spd, eta=0):
                self.progress = pct
                self.uploaded_bytes = cur
                self.file_size = tot
                self.speed_mb = spd
                self.eta_sec = eta

            self.res = upload_file_directly_to_gdrive(
                self.file_path,
                original_filename=self.filename,
                folder_id=self.folder_id,
                progress_callback=_cb,
                skip_if_exists=self.skip_if_exists,
                pause_event=self.pause_event,
                cancel_event=self.cancel_event,
            )
            if self.cancel_event.is_set() or (self.res and self.res.get('cancelled')):
                self.status = "cancelled"
            elif self.res and self.res.get('skipped'):
                self.status = "skipped"
            else:
                self.status = "success"
        except Exception as e:
            if self.cancel_event.is_set():
                self.status = "cancelled"
            else:
                self.error = e
                self.status = "failed"


if "_ACTIVE_GDRIVE_UPLOADS" not in globals():
    _ACTIVE_GDRIVE_UPLOADS = {}


def get_or_create_upload_task(file_path, filename, folder_id, skip_if_exists=False, pause_event=None):
    """取得現有進行中的上傳任務，或建立並啟動新任務（單例保存在模組中，不受 rerun 影響）。"""
    task = _ACTIVE_GDRIVE_UPLOADS.get(filename)
    if task and task.status == "uploading" and task.thread and task.thread.is_alive():
        return task
    task = GDriveBackgroundUploadTask(file_path, filename, folder_id, skip_if_exists, pause_event or _GLOBAL_PAUSE_EVENT)
    _ACTIVE_GDRIVE_UPLOADS[filename] = task
    task.start()
    return task


def get_active_upload_task(filename):
    """查詢是否有相同檔名且正在上傳中的背景任務。"""
    task = _ACTIVE_GDRIVE_UPLOADS.get(filename)
    if task and task.status == "uploading" and task.thread and task.thread.is_alive():
        return task
    for k, t in list(_ACTIVE_GDRIVE_UPLOADS.items()):
        if t.filename == filename and t.status == "uploading":
            return t
    return None


def cancel_upload_task(filename=None):
    """
    停止指定的背景上傳任務；若 filename 為 None，則停止所有正在進行的背景上傳任務。
    立即發送中斷訊號，線程秒級安全終止。
    """
    if filename:
        task = _ACTIVE_GDRIVE_UPLOADS.pop(filename, None)
        if task:
            task.cancel()
    else:
        for k, task in list(_ACTIVE_GDRIVE_UPLOADS.items()):
            task.cancel()
        _ACTIVE_GDRIVE_UPLOADS.clear()


def cancel_all_upload_tasks():
    """停止所有背景上傳任務。"""
    cancel_upload_task(None)


def remove_upload_task(filename):
    """上傳完成或失敗後移除任務。"""
    _ACTIVE_GDRIVE_UPLOADS.pop(filename, None)
