# -*- coding: utf-8 -*-
"""
Media Downloader CLI 入口

支援 `--remote-colab` 模式：
1. 本機輕量解析抽離（僅取得 title、m3u8_url、headers，不落地下載影片）。
2. 透過 `colab` CLI 自動上傳 `rclone.conf` 與任務清單至 Colab VM 下載並以 `rclone move` 直傳 Google Drive。
"""

from __future__ import annotations

import argparse
from pathlib import Path
import sys
from typing import Sequence

from extractor import dump_metadata_json, extract_batch_metadata
from remote_colab import RemoteColabConfig, dispatch_remote_colab


def _load_urls_from_file(file_path: str) -> list[str]:
    """從文字檔讀取 URL 清單，自動略過空白行與 `#` 註解。"""
    path = Path(file_path).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"找不到 URL 清單檔案: {file_path}")
    urls: list[str] = []
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        urls.append(line)
    return urls


def build_parser() -> argparse.ArgumentParser:
    """建立 CLI 參數解析器。"""
    parser = argparse.ArgumentParser(
        prog="media-download",
        description="Media Downloader CLI（支援本機輕量解析與 Colab + rclone 遠端直傳 Google Drive）",
    )
    parser.add_argument(
        "urls",
        nargs="*",
        help="要處理的影片頁面網址（支援單筆或多筆）",
    )
    parser.add_argument(
        "-f",
        "--file",
        dest="url_file",
        help="包含批次網址的文字檔路徑（每行一筆，支援 # 註解）",
    )
    parser.add_argument(
        "--remote-colab",
        action="store_true",
        help="啟用 Colab + rclone 遠端下載直傳 Google Drive 模式（本機不落地）",
    )
    parser.add_argument(
        "--extract-only",
        action="store_true",
        help="僅執行本機輕量解析並輸出 (title, m3u8_url, headers) JSON，不派送 Colab",
    )
    parser.add_argument(
        "--rclone-conf",
        default=None,
        help="本機 rclone.conf 路徑（預設 ~/.config/rclone/rclone.conf）",
    )
    parser.add_argument(
        "--rclone-remote",
        default="gdrive:MediaDownload",
        help="rclone 遠端目標路徑（預設 gdrive:MediaDownload）",
    )
    parser.add_argument(
        "--gpu",
        default=None,
        help="Colab 加速器類型（例如 T4, L4, A100；預設為 CPU）",
    )
    parser.add_argument(
        "--quality",
        default="auto",
        help="畫質偏好（預設 auto，例如 720p, 1080p）",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=1800,
        help="Colab 遠端執行逾時秒數（預設 1800）",
    )
    parser.add_argument(
        "--use-colab-run",
        action="store_true",
        help="改用 `colab run` 單一自包含腳本模式執行（預設為 new/upload/exec/stop）",
    )
    parser.add_argument(
        "--session-name",
        default=None,
        help="指定 Colab session 名稱（預設自動產生）",
    )
    parser.add_argument(
        "--colab-config",
        default=None,
        help="傳給 `colab --config` 的設定檔路徑（用於多任務隔離）",
    )
    parser.add_argument(
        "--include-non-m3u8",
        action="store_true",
        help="保留非 m3u8 串流直鏈（預設僅保留 m3u8 / HLS）",
    )
    parser.add_argument(
        "--json-out",
        default=None,
        help="將解析後的 metadata JSON 寫入指定檔案路徑",
    )
    return parser


def collect_target_urls(args: argparse.Namespace) -> list[str]:
    """彙整命令列與檔案輸入的目標 URL。"""
    urls = [u.strip() for u in (args.urls or []) if u and u.strip() and not u.strip().startswith("#")]
    if args.url_file:
        urls.extend(_load_urls_from_file(args.url_file))
    return urls


def run_cli(argv: Sequence[str] | None = None) -> int:
    """執行 CLI 主流程並回傳結束碼。"""
    parser = build_parser()
    args = parser.parse_args(argv)

    if not args.remote_colab and not args.extract_only:
        parser.print_help()
        print("\n💡 提示：若要啟動網頁介面，請執行 `streamlit run app.py`；若要遠端下載請加上 `--remote-colab`。", file=sys.stderr)
        return 2

    try:
        target_urls = collect_target_urls(args)
    except FileNotFoundError as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 2

    if not target_urls:
        print("❌ 請至少提供一個網址（位置參數或 --file）。", file=sys.stderr)
        return 2

    def _log(msg: str) -> None:
        print(msg, file=sys.stderr)

    _log(f"🔍 開始本機輕量解析（共 {len(target_urls)} 筆，不落地下載）...")
    metadata_items = extract_batch_metadata(
        target_urls,
        pref_quality=args.quality,
        only_m3u8=not args.include_non_m3u8,
        skip_errors=True,
        log_cb=_log,
    )

    if not metadata_items:
        print("❌ 未解析出任何可派送的串流項目。", file=sys.stderr)
        return 1

    json_payload = dump_metadata_json(metadata_items, indent=2)
    if args.json_out:
        Path(args.json_out).write_text(json_payload, encoding="utf-8")
        _log(f"📝 已輸出解析結果至 {args.json_out}")

    if args.extract_only:
        print(json_payload)
        return 0

    config = RemoteColabConfig(
        rclone_conf_path=args.rclone_conf,
        rclone_remote=args.rclone_remote,
        session_name=args.session_name,
        gpu=args.gpu,
        timeout=args.timeout,
        use_colab_run=args.use_colab_run,
        config_path=args.colab_config,
    )
    tasks = [item.to_dict() for item in metadata_items]

    _log(f"🚀 派送 {len(tasks)} 筆任務至 Colab（目標：{config.rclone_remote}）...")
    result = dispatch_remote_colab(tasks, config=config, on_log=_log)

    if result.ok:
        print(f"✅ 遠端下載與 Google Drive 直傳完成（Session: {result.session_name}，成功 {len(result.succeeded)} 筆）")
        return 0

    print(
        f"❌ 遠端執行失敗（Session: {result.session_name}，exit_code={result.exit_code}）：{result.error}",
        file=sys.stderr,
    )
    return result.exit_code or 1


def main() -> None:
    """CLI 進入點。"""
    sys.exit(run_cli())


if __name__ == "__main__":
    main()
