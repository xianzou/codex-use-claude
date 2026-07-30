"""task_manager.py

任务管理模块。对应架构文档「八、Python 模块 / task.py」。

仅负责任务文件本身：
  1. 接收外部传入的 task.md（路径或纯文本描述）
  2. 把任务登记到 .agent/tasks/task-NNN.md
  3. 生成注入给 Claude 的提示语

Worker History 与结果落盘已收口到 logger.py。
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from visible_protocol import build_turn_sidecar_instruction


def _safe_int(text: str) -> str:
    """提取字符串里的数字，凑成 3 位编号。"""
    digits = re.sub(r"\D", "", text or "")
    n = int(digits) if digits else 0
    return f"{n:03d}"


@dataclass
class TaskInfo:
    """单个任务的元信息。"""

    task_id: str            # 例如 001
    task_path: Path         # .agent/tasks/task-001.md
    content: str            # 任务正文
    created_at: float = field(default_factory=time.time)

    def build_prompt(
        self,
        completion_status_file: str | None = None,
        *,
        run_id: str | None = None,
        turn_index: int | None = None,
    ) -> str:
        """生成首轮注入给 Claude 的提示语。"""
        # 用绝对路径，避免 Claude 在子目录里找不到文件。
        abs_path = str(self.task_path.resolve()).replace("\\", "/")
        prompt = (
            f"请阅读 {abs_path} 后开始工作。"
            "默认你已经位于项目根目录，请直接按任务要求实现。"
            "优先遵守任务正文给出的阅读范围，从指定文件和符号开始，不要为了建立上下文而进行无关的全仓扫描。"
            "只有直接调用关系、编译错误或测试失败提供具体证据时才扩大阅读范围，并在完成摘要中说明扩展原因和新增范围。"
            "常规读取、编辑、构建和测试请直接继续，不必向用户重复确认。"
            "删除文件/目录或执行会改变 Git 历史、暂存区、工作区或远端的操作前，请说明具体影响并等待人工确认。"
            "除非任务正文明确要求，否则不要执行其他危险、破坏性命令或无关的大范围改动。"
            "如果遇到需要人工确认的交互，请停在当前界面等待，不要继续尝试其他操作。"
            "完成本轮任务后，请在最后明确输出“此轮任务已完成，等待验收。”，并停在当前会话等待验收结果。"
        )
        if completion_status_file and run_id and turn_index:
            prompt += build_turn_sidecar_instruction(
                sidecar_path=completion_status_file,
                run_id=run_id,
                task_id=self.task_id,
                turn_index=turn_index,
            )
        return prompt

    @property
    def prompt(self) -> str:
        """兼容旧调用的默认提示语。"""
        return self.build_prompt()

    def build_followup_prompt(
        self,
        completion_status_file: str | None = None,
        *,
        run_id: str | None = None,
        turn_index: int | None = None,
    ) -> str:
        """生成同一 visible 会话中的返修提示语。"""
        abs_path = str(self.task_path.resolve()).replace("\\", "/")
        prompt = (
            "当前仍在同一个 visible Claude 会话中继续返修。"
            f"请阅读 {abs_path} 后继续修改当前实现。"
            "优先复用你已经掌握的上下文，不要重新开始新会话，不要把任务当成全新项目。"
            "优先遵守任务正文给出的阅读范围，不要重新进行无关的全仓扫描。"
            "只有直接调用关系、编译错误或测试失败提供具体证据时才扩大阅读范围，并在完成摘要中说明扩展原因和新增范围。"
            "常规读取、编辑、构建和测试请直接继续，不必向用户重复确认。"
            "删除文件/目录或执行会改变 Git 历史、暂存区、工作区或远端的操作前，请说明具体影响并等待人工确认。"
            "除非任务正文明确要求，否则不要执行其他危险、破坏性命令或无关的大范围改动。"
            "如果再次遇到需要人工确认的交互，请停在当前界面等待。"
            "完成本轮返修后，请在最后明确输出“此轮任务已完成，等待验收。”，并停在当前会话等待验收结果。"
        )
        if completion_status_file and run_id and turn_index:
            prompt += build_turn_sidecar_instruction(
                sidecar_path=completion_status_file,
                run_id=run_id,
                task_id=self.task_id,
                turn_index=turn_index,
            )
        return prompt

    @property
    def followup_prompt(self) -> str:
        """兼容旧调用的默认返修提示语。"""
        return self.build_followup_prompt()


class TaskManager:
    """管理 .agent/tasks 下的任务文件。"""

    def __init__(self, tasks_dir: str | Path = ".agent/tasks"):
        self.tasks_dir = Path(tasks_dir)
        self.tasks_dir.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------ #
    # 编号
    # ------------------------------------------------------------------ #
    def next_task_id(self) -> str:
        """扫描已有 task-NNN.md，返回下一个编号。"""
        existing = []
        for p in self.tasks_dir.glob("task-*.md"):
            m = re.search(r"task-(\d+)\.md$", p.name)
            if m:
                existing.append(int(m.group(1)))
        nxt = (max(existing) + 1) if existing else 1
        return f"{nxt:03d}"

    # ------------------------------------------------------------------ #
    # 创建 / 加载任务
    # ------------------------------------------------------------------ #
    def create_task(self, source: str | Path, task_id: str | None = None) -> TaskInfo:
        """登记一个任务。

        source 可以是：
          - 已存在的 task.md 文件路径：会复制其内容
          - 一段纯文本任务描述：直接作为任务正文
        """
        task_id = task_id or self.next_task_id()
        task_path = (self.tasks_dir / f"task-{task_id}.md").resolve()

        src = Path(source)
        if src.is_file():
            content = src.read_text(encoding="utf-8")
        else:
            content = str(source)

        # 写入登记后的任务文件
        task_path.write_text(content, encoding="utf-8")
        return TaskInfo(task_id=task_id, task_path=task_path, content=content)

    def load_task(self, task_path: str | Path) -> TaskInfo:
        """直接读取一个已存在的 task.md（不重新编号）。"""
        p = Path(task_path).resolve()
        if not p.is_file():
            raise FileNotFoundError(f"任务文件不存在: {p}")
        content = p.read_text(encoding="utf-8")
        m = re.search(r"task-(\d+)\.md$", p.name)
        task_id = _safe_int(m.group(1)) if m else "000"
        return TaskInfo(task_id=task_id, task_path=p, content=content)


__all__ = ["TaskManager", "TaskInfo"]
