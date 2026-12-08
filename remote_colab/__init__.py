# -*- coding: utf-8 -*-
"""
Google Colab 遠端執行模組

匯出 Colab CLI 調度器、資料結構與指令建構函式。
"""

from __future__ import annotations

from .colab_runner import (
    EVENT_PREFIX,
    RemoteColabConfig,
    RemoteColabResult,
    RemoteMediaTask,
    build_exec_cmd,
    build_new_cmd,
    build_run_cmd,
    build_stop_cmd,
    build_upload_cmd,
    dispatch_remote_colab,
    find_colab_bin,
    normalize_tasks,
    resolve_rclone_conf,
)

__all__ = [
    "EVENT_PREFIX",
    "RemoteColabConfig",
    "RemoteColabResult",
    "RemoteMediaTask",
    "build_exec_cmd",
    "build_new_cmd",
    "build_run_cmd",
    "build_stop_cmd",
    "build_upload_cmd",
    "dispatch_remote_colab",
    "find_colab_bin",
    "normalize_tasks",
    "resolve_rclone_conf",
]
