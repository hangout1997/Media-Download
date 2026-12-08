# HANDOFF — Colab + rclone 遠端下載整合

- **分支**：`feat/remote-colab-rclone`
- **日期**：2026-12-09

## 本次完成項目
1. **本機輕量解析抽離層 (`extractor/`)**：
   - `extractor/metadata.py`：提供 `MediaMetadata`、`extract_m3u8_metadata()`、`extract_batch_metadata()`、`dump_metadata_json()`。
   - 包裝 `parsers.get_media_items()`，只輸出 `(title, m3u8_url, headers)` 等中繼資料，不觸發本機 `ffmpeg` / `yt-dlp` 影片下載。
2. **Colab + rclone 遠端執行模組 (`remote_colab/`)**：
   - `remote_colab/colab_runner.py`：透過 `colab` CLI 執行 `new` → `upload`（`rclone.conf`、`tasks.json`）→ `exec`（`remote_dl.py`）或 `run` 模式，並於 `finally` 強制呼叫 `colab stop` 釋放 VM。
   - `remote_colab/remote_dl.py`：Colab VM 端純標準庫腳本，自動檢查/安裝 `ffmpeg` 與 `rclone`，將 `Referer` / `User-Agent` 等標頭寫入 `-headers` / `-user_agent` 下載封裝後以 `rclone move` 直傳 Google Drive 並清理暫存。
3. **CLI 整合入口 (`cli.py`)**：
   - 新增 `--remote-colab`、`--extract-only`、`-f/--file`、`--rclone-conf`、`--rclone-remote`、`--gpu`、`--use-colab-run` 等參數。

## 已知注意事項 / 後續可擴充
- 執行 `--remote-colab` 前，本機需先完成 `colab` CLI 認證（`colab whoami`）並備妥含 Google Drive remote 的 `rclone.conf`。
- 若需在 Streamlit UI (`ui/tab_download.py`) 切換使用 `rclone` 直傳取代既有 `gdrive_token.json` API，可再於 `ui/components.py` 呼叫 `remote_colab.dispatch_remote_colab`。
