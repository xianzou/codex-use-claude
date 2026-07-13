"""config.py

统一配置模块。对应架构文档「八、Python 模块 / config.py」。

负责集中读取与持有所有运行参数：
  - Claude 路径
  - PowerShell 路径
  - 工作目录
  - 超时配置
  - 终端尺寸 / 行为开关
  - 日志与任务目录

其它模块不再各自散落这些配置，一律从 Config 取。
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from pathlib import Path


@dataclass
class Config:
    """Agent Runtime 的全部运行参数。"""

    # ---- 任务 ----
    task: str = ""                 # task.md 路径，或一段任务描述
    project_dir: str = "."         # Claude Worker 的工作目录
    mode: str = "hidden"           # 运行模式：hidden(ConPTY) / visible(真实终端)

    # ---- 可执行文件 ----
    pwsh_path: str = "pwsh"        # PowerShell 7
    claude_cmd: str = "claude"     # Claude Code 命令（可带参数）

    # ---- 超时 ----
    ready_timeout: float = 60.0    # 等待 Claude 就绪
    pwsh_ready_timeout: float = 15.0  # 等待 PowerShell 提示符
    completion_idle: float = 12.0  # 判定任务完成的输出静默秒数
    final_exit_timeout: float = 20.0  # shutdown 后等待 Claude 自行退出的最长时间
    visible_startup_delay: float = 8.0  # visible mode 启动后等待输入框稳定的秒数
    visible_detect_window: float = 20.0  # visible mode 关键早期状态检测窗口秒数

    # ---- 终端尺寸 ----
    cols: int = 140
    rows: int = 38

    # ---- 行为开关 ----
    auto_exit: bool = True         # 完成后自动 /exit 退出 Claude
    no_new_tab: bool = False       # 不新开 Windows Terminal 标签页

    # ---- 目录 ----
    log_dir: str = "logs"
    agent_dir: str = ".agent"

    # ------------------------------------------------------------------ #
    @classmethod
    def from_args(cls, args: argparse.Namespace) -> "Config":
        """从命令行参数构造。"""
        return cls(
            task=args.task,
            project_dir=args.project,
            mode=getattr(args, "mode", "hidden"),
            pwsh_path=args.pwsh,
            claude_cmd=args.claude,
            ready_timeout=args.ready_timeout,
            completion_idle=args.completion_idle,
            visible_startup_delay=getattr(args, "visible_startup_delay", 8.0),
            visible_detect_window=getattr(args, "visible_detect_window", 20.0),
            auto_exit=not args.no_auto_exit,
            no_new_tab=args.no_new_tab,
        )

    # ------------------------------------------------------------------ #
    # 派生路径
    # ------------------------------------------------------------------ #
    def resolved_project(self) -> str:
        return str(Path(self.project_dir).resolve())

    @property
    def tasks_dir(self) -> Path:
        return Path(self.agent_dir) / "tasks"

    @property
    def history_dir(self) -> Path:
        return Path(self.agent_dir) / "history"

    @property
    def runs_dir(self) -> Path:
        return Path(self.agent_dir) / "runs"


__all__ = ["Config"]
