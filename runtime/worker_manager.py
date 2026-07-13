"""worker_manager.py

Worker 管理器。对应架构文档「八、Python 模块 / delegate.py 的等待逻辑」与
「十、Worker 生命周期」。

负责：
  - 根据任务创建 hidden mode 的 ClaudeWorker
  - 编排 Worker 的生命周期（启动 -> Claude -> 注入 -> 完成 -> 退出）
  - 通过 Logger 收集结果并写入历史

配置统一来自 config.Config；日志/历史统一走 logger.Logger。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path

from claude_worker import ClaudeWorker, WorkerResult, WorkerState
from config import Config
from logger import Logger
from task_manager import TaskInfo, TaskManager


@dataclass
class DelegateResult:
    task_id: str
    task_path: Path
    project_dir: str
    exit_code: int
    duration: float
    state: WorkerState
    summary: str


class WorkerManager:
    """创建并管理 hidden mode 的 ClaudeWorker。"""

    def __init__(self, config: Config, logger: Logger):
        self.config = config
        self.logger = logger
        self.task_manager = TaskManager(config.tasks_dir)
        self.workers: list[ClaudeWorker] = []

    # ------------------------------------------------------------------ #
    def delegate(self, task: TaskInfo) -> DelegateResult:
        """把一个任务委派给 hidden mode 的 Claude Worker。"""
        project_dir = self.config.resolved_project()
        worker = ClaudeWorker(self.config, self.logger)
        self.workers.append(worker)

        t0 = time.monotonic()
        result: WorkerResult = worker.run(task.prompt)
        duration = time.monotonic() - t0

        # 写历史（统一由 Logger 负责）
        self.logger.write_history(
            task.task_id,
            project_dir=project_dir,
            exit_code=result.exit_code,
            duration=duration,
            summary=result.summary,
            state=result.state.value,
        )

        return DelegateResult(
            task_id=task.task_id,
            task_path=task.task_path,
            project_dir=project_dir,
            exit_code=result.exit_code,
            duration=duration,
            state=result.state,
            summary=result.summary,
        )


__all__ = ["WorkerManager", "DelegateResult"]
