"""logger.py

统一日志模块。对应架构文档「八、Python 模块 / logger.py」。

负责：
  - 运行日志：Worker 的 PTY 原始输出落盘到 logs/
  - Worker History：每次执行的结构化历史写到 .agent/history/
  - 结果摘要落盘：父子进程之间的结果文件 IPC（也用于验收摘要）

其它模块不再各自打开日志文件或写历史，一律通过 Logger。
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Any


class Logger:
    """统一的日志 / 历史 / 结果落盘。"""

    def __init__(self, log_dir: str | Path = "logs", history_dir: str | Path = ".agent/history"):
        self.log_dir = Path(log_dir)
        self.history_dir = Path(history_dir)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.history_dir.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------ #
    # 运行日志（PTY 原始输出）
    # ------------------------------------------------------------------ #
    def open_run_log(self) -> tuple[Path, "object"]:
        """新建一个运行日志文件，返回 (路径, 已以二进制写方式打开的句柄)。"""
        path = self.log_dir / f"worker-{time.strftime('%Y%m%d-%H%M%S')}.log"
        return path, path.open("wb")

    # ------------------------------------------------------------------ #
    # 运行时日志行（输出到 stdout，与 PTY 输出区分）
    # ------------------------------------------------------------------ #
    @staticmethod
    def emit(msg: str, *, console: bool = True) -> None:
        if not console:
            return
        try:
            sys.stdout.write(f"\n{msg}\n")
            sys.stdout.flush()
        except Exception:
            pass

    # ------------------------------------------------------------------ #
    # Worker History
    # ------------------------------------------------------------------ #
    def write_history(
        self,
        task_id: str,
        *,
        project_dir: str,
        exit_code: int,
        duration: float,
        summary: str = "",
        state: str = "",
    ) -> Path:
        """把一次 Worker 执行结果写入 .agent/history/task-NNN-<ts>.md。"""
        ts = time.strftime("%Y%m%d-%H%M%S")
        hist_path = self.history_dir / f"task-{task_id}-{ts}.md"
        lines = [
            "# Worker History",
            "",
            f"- task_id: {task_id}",
            f"- project: {project_dir}",
            f"- state: {state}",
            f"- exit_code: {exit_code}",
            f"- duration: {duration:.2f}s",
            f"- recorded_at: {ts}",
            "",
            "## Summary",
            "",
            summary.strip() or "(无)",
            "",
        ]
        hist_path.write_text("\n".join(lines), encoding="utf-8")
        return hist_path

    # ------------------------------------------------------------------ #
    # 结果文件 IPC（父进程 <-> 子进程）
    # ------------------------------------------------------------------ #
    def write_result(self, path: str | Path, payload: dict[str, Any]) -> None:
        """原子地把结果 JSON 写入 path，供父进程读取。"""
        tmp = str(path) + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
            os.replace(tmp, path)
        except Exception as e:
            self.emit(f"[logger] 写结果文件失败: {e!r}")

    def read_result(self, path: str | Path) -> dict[str, Any] | None:
        """读取结果文件；不存在或损坏时返回 None。"""
        p = Path(path)
        if not p.exists():
            return None
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return None

    def delete_result(self, path: str | Path) -> None:
        try:
            Path(path).unlink(missing_ok=True)
        except Exception:
            pass


__all__ = ["Logger"]
