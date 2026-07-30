"""delegate.py

Agent Runtime 入口。对应架构文档「八、Python 模块 / delegate.py」。

职责：
  1. 接收任务（task.md 路径或任务描述）
  2. hidden mode：在新的 Windows Terminal Tab 中启动自己（--child）
  3. hidden mode 子进程通过 ConPTY 启动 PowerShell 7 + Claude Code
  4. visible mode：在真实 Windows Terminal 中直接启动 visible_worker + Claude
  5. 把结果（ExitCode / Summary / Duration）回写给父进程，
     父进程以 Claude 的退出码退出（让 Codex 能同步等待）

配置统一来自 config.Config；日志/历史/结果落盘统一走 logger.Logger。

用法：
  # 委派一个已有的 task.md
  python delegate.py --task .agent/tasks/task-001.md --project D:/myapp

  # 直接委派一段任务描述（会自动生成 task-NNN.md）
  python delegate.py --task "实现 JWT 登录" --project D:/myapp
"""

from __future__ import annotations

import argparse
import base64
import ctypes
import hashlib
import json
import msvcrt
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from contextlib import contextmanager

from config import Config
from logger import Logger
from task_manager import TaskManager
from visible_protocol import (
    SIDECAR_PHASE_CANDIDATE,
    SIDECAR_PHASE_COMPLETED,
    build_turn_sidecar_payload,
    validate_turn_sidecar,
)


# ---------------------------------------------------------------------- #
# 参数
# ---------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="delegate",
        description="Agent Runtime —— 把任务委派给一个真实可见的 Claude Code Worker。",
    )
    p.add_argument("--task", required=False, help="task.md 路径，或一段任务描述文本")
    p.add_argument("--project", default=".", help="Claude Worker 的工作目录（项目根）")
    p.add_argument(
        "--mode",
        choices=("hidden", "visible"),
        default="hidden",
        help="运行模式：hidden=ConPTY worker；visible=真实终端直连 Claude",
    )
    p.add_argument("--pwsh", default="pwsh", help="PowerShell 7 可执行文件（默认 pwsh）")
    p.add_argument("--claude", default="claude", help="Claude Code 命令（默认 claude，可带参数）")
    p.add_argument(
        "--claude-effort",
        choices=("low", "medium", "high", "xhigh", "max"),
        default=None,
        help="覆盖新 visible 会话的 Claude 推理等级；默认按任务内容选择 low/medium/high/xhigh",
    )
    p.add_argument("--ready-timeout", type=float, default=60.0, help="等待 Claude 就绪的超时秒数")
    p.add_argument("--completion-idle", type=float, default=12.0, help="判定完成的输出静默秒数")
    p.add_argument(
        "--visible-startup-delay",
        type=float,
        default=8.0,
        help="visible mode 下等待 Claude 输入框稳定后再注入任务的秒数",
    )
    p.add_argument(
        "--visible-detect-window",
        type=float,
        default=20.0,
        help="visible mode 在启动后的关键阶段保留状态检测的秒数",
    )
    p.add_argument(
        "--visible-wait",
        choices=("startup", "handoff"),
        default="startup",
        help="visible mode new-tab 的父进程等待策略：startup=会话稳定启动后即返回；handoff=等待到可交接状态",
    )
    p.add_argument("--no-auto-exit", action="store_true", help="不自动退出 Claude，保持会话直到手动退出")
    p.add_argument("--no-new-tab", action="store_true", help="不新开 Windows Terminal 标签页，直接在当前终端运行")
    p.add_argument("--child", action="store_true", help="（内部）表示已是新标签页中的子进程")
    p.add_argument("--result-file", default=None, help="（内部）子进程把结果写入该文件，供父进程读取")
    p.add_argument("--status-file", default=None, help="（内部）子进程心跳/状态文件，供父进程感知异常关闭")
    p.add_argument("--confirm-visible-complete", action="store_true", help="手动把当前 visible 会话标记为等待验收")
    p.add_argument("--list-visible-sessions", action="store_true", help="列出当前 project 下活动中的 visible 会话")
    p.add_argument("--wait-visible-session", action="store_true", help="阻塞等待指定 visible 会话达到目标状态")
    p.add_argument(
        "--wait-until",
        choices=("review", "approval", "input", "handoff", "exit"),
        default="review",
        help="wait-visible-session 的返回目标；默认 review=等待最终完成",
    )
    p.add_argument(
        "--wait-timeout",
        type=float,
        default=0.0,
        help="wait-visible-session 的超时秒数；0 表示不设超时",
    )
    p.add_argument(
        "--wait-poll-interval",
        type=float,
        default=2.0,
        help="wait-visible-session 的轮询间隔秒数",
    )
    p.add_argument("--session-id", default=None, help="visible 会话标识；指定后向该会话 followup，或用该标识新建会话")
    p.add_argument("--run-id", default=None, help="visible 运行标识；可用于等待/排查特定会话")
    return p


def _constrain_stdio_utf8() -> None:
    """让 Windows 控制台以 UTF-8 输入输出，避免中文乱码。"""
    for stream in (sys.stdout, sys.stderr, sys.stdin):
        try:
            stream.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
        except Exception:
            pass


_WS_RE = re.compile(r"\s+")
# 残留终端控制序列/控制字符的兜底清洗（Summary 已在 worker 里清洗过，这里再加一道保险）
_CTRL_RE = re.compile(
    r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"   # OSC
    r"|\x1b\[[0-9;?<>=]*[a-zA-Z]"          # CSI
    r"|[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]"   # 其它控制字符（保留 \t \n \r 交给 _WS_RE 折叠）
)
_HEARTBEAT_INTERVAL = 3.0
_HEARTBEAT_STALE_TIMEOUT = 15.0
_CHILD_STARTUP_GRACE = 20.0
_VISIBLE_REUSE_BLOCKING_STATES = {
    "WaitingWorkspaceTrust",
    "WaitingUserApproval",
    "WaitingLogin",
    "WaitingStartupConfirm",
}
_VISIBLE_HANDOFF_STATES = {
    "WaitingNextInstruction",
    "WaitingUserInput",
    "WaitingUserApproval",
}
_VISIBLE_STARTUP_TRANSIENT_STATES = {
    "Starting",
    "LaunchingClaude",
}
_DEFAULT_MAX_VISIBLE_SESSIONS = 3


def _claude_user_state_file() -> Path:
    """返回 Claude Code 保存项目状态（含 workspace trust）的文件。"""
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    if config_dir:
        return Path(config_dir).expanduser() / ".claude.json"
    return Path.home() / ".claude.json"


def _claude_settings_file() -> Path:
    """返回 Claude Code 官方用户级 settings.json 的位置。"""
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    if config_dir:
        return Path(config_dir).expanduser() / "settings.json"
    return Path.home() / ".claude" / "settings.json"


def _same_workspace_path(left: str, right: str) -> bool:
    return os.path.normcase(os.path.normpath(left)) == os.path.normcase(os.path.normpath(right))


def _file_fingerprint(path: Path) -> tuple[int, int] | None:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return stat.st_mtime_ns, stat.st_size


def _workspace_is_trusted(project_dir: str) -> tuple[bool, str]:
    """只读判断 Claude 是否已接受当前项目的工作区信任确认。"""
    if not os.path.isdir(project_dir):
        return False, "项目目录不存在，按未信任处理。"

    state_file = _claude_user_state_file()
    try:
        state = json.loads(state_file.read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            return False, "Claude 用户状态不是 JSON 对象，按未信任处理。"
        projects = state.get("projects")
        if not isinstance(projects, dict):
            return False, "Claude 用户状态中没有有效的 projects 记录，按未信任处理。"
        project_state = next(
            (value for key, value in projects.items() if _same_workspace_path(str(key), project_dir)),
            None,
        )
        if not isinstance(project_state, dict):
            return False, "Claude 用户状态中没有当前项目记录，按未信任处理。"
        if project_state.get("hasTrustDialogAccepted") is True:
            return True, "当前项目已被 Claude 标记为受信任。"
        return False, "当前项目尚未通过 Claude 工作区信任确认。"
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return False, f"无法读取 Claude workspace 信任状态，按未信任处理：{exc!s}"


_CLAUDE_AUTO_ASK_RULES = (
    "Bash(rm *)",
    "Bash(rmdir *)",
    "Bash(del *)",
    "Bash(erase *)",
    "Bash(rd *)",
    "Bash(Remove-Item *)",
    "Bash(git add *)",
    "Bash(git commit *)",
    "Bash(git push *)",
    "Bash(git pull *)",
    "Bash(git reset *)",
    "Bash(git clean *)",
    "Bash(git restore *)",
    "Bash(git rebase *)",
    "Bash(git merge *)",
    "Bash(git cherry-pick *)",
    "Bash(git revert *)",
    "Bash(git checkout *)",
    "Bash(git switch *)",
    "Bash(git stash *)",
)


def _configure_claude_auto_permissions() -> tuple[bool, str]:
    """合并用户级 Claude Auto 权限配置，不触碰 .claude.json。"""
    settings_file = _claude_settings_file()
    try:
        original_fingerprint = _file_fingerprint(settings_file)
        if original_fingerprint is None:
            settings: dict[str, object] = {}
        else:
            settings = json.loads(settings_file.read_text(encoding="utf-8"))
            if not isinstance(settings, dict):
                return False, "Claude settings.json 不是 JSON 对象，未修改。"
        permissions = settings.get("permissions")
        if permissions is None:
            permissions = {}
            settings["permissions"] = permissions
        if not isinstance(permissions, dict):
            return False, "Claude settings.json 的 permissions 字段格式无效，未修改。"
        existing_ask = permissions.get("ask", [])
        if not isinstance(existing_ask, list) or not all(isinstance(item, str) for item in existing_ask):
            return False, "Claude settings.json 的 permissions.ask 字段格式无效，未修改。"
        merged_ask = list(dict.fromkeys([*existing_ask, *_CLAUDE_AUTO_ASK_RULES]))
        permissions["defaultMode"] = "auto"
        permissions["ask"] = merged_ask
        auto_mode = settings.get("autoMode")
        if auto_mode is None:
            auto_mode = {}
            settings["autoMode"] = auto_mode
        if not isinstance(auto_mode, dict):
            return False, "Claude settings.json 的 autoMode 字段格式无效，未修改。"
        auto_mode["classifyAllShell"] = True
        serialized = json.dumps(settings, ensure_ascii=False, indent=2) + "\n"
        if original_fingerprint is not None and settings_file.read_text(encoding="utf-8") == serialized:
            return True, "Claude Auto 权限配置已符合默认策略。"
        settings_file.parent.mkdir(parents=True, exist_ok=True)
        temp_file = settings_file.with_name(f".{settings_file.name}.{os.getpid()}.{time.time_ns()}.tmp")
        try:
            temp_file.write_text(serialized, encoding="utf-8")
            if _file_fingerprint(settings_file) != original_fingerprint:
                return False, "Claude settings.json 在更新期间发生变化，未修改。"
            if original_fingerprint is not None:
                shutil.copy2(settings_file, settings_file.with_name(f"{settings_file.name}.agent-runtime.bak"))
            os.replace(temp_file, settings_file)
        finally:
            temp_file.unlink(missing_ok=True)
        return True, "已合并 Claude Auto 权限配置（常规操作自动，删除和 Git 变更仍需确认）。"
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return False, f"无法更新 Claude Auto 权限配置：{exc!s}"


def _select_claude_effort(task_text: str, explicit_effort: str | None = None) -> tuple[str, tuple[str, ...]]:
    """基于任务文本做确定性 effort 分级；自动选择永不使用 max。"""
    if explicit_effort:
        return explicit_effort, ("命令行显式指定",)
    text = str(task_text or "").lower()
    xhigh_markers = ("架构", "迁移", "权限", "认证", "安全", "并发", "支付", "资金", "financial", "security", "auth", "migration", "concurrency", "architecture")
    high_markers = ("排查", "调试", "根因", "性能", "跨模块", "多模块", "全量", "回归", "integration", "debug", "performance", "refactor", "multiple files", "cross-module")
    low_markers = ("拼写", "文案", "注释", "格式", "readme", "markdown", "typo", "rename", "机械")
    if any(marker in text for marker in xhigh_markers):
        return "xhigh", ("涉及架构、安全、迁移或高风险领域",)
    if any(marker in text for marker in high_markers):
        return "high", ("涉及跨模块、排障、性能或全面验证",)
    if any(marker in text for marker in low_markers):
        return "low", ("属于文档、格式或明确机械修改",)
    return "medium", ("常规实现任务",)


def _claude_command_with_effort(command: str, effort: str) -> str:
    """为 Claude 命令追加 effort；调用方命令已有 --effort 时不重复追加。"""
    if re.search(r"(?:^|\s)--effort(?:\s|=)", command):
        return command
    return f"{command} --effort {effort}"


def _visible_registry_file(project_dir: str) -> Path:
    digest = hashlib.sha1(project_dir.lower().encode("utf-8")).hexdigest()[:12]
    return Path(tempfile.gettempdir()) / f"agent-runtime-visible-{digest}.json"


def _visible_registry_lock_file(project_dir: str) -> Path:
    digest = hashlib.sha1(project_dir.lower().encode("utf-8")).hexdigest()[:12]
    return Path(tempfile.gettempdir()) / f"agent-runtime-visible-{digest}.lock"


@contextmanager
def _acquire_visible_registry_lock(project_dir: str):
    lock_file = _visible_registry_lock_file(project_dir)
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_file, "a+b") as handle:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        try:
            yield
        finally:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


def _visible_lock_file(project_dir: str) -> Path:
    """兼容旧测试/旧数据命名；当前文件内容已升级为 registry。"""
    return _visible_registry_file(project_dir)


def _oneline(text: str, limit: int = 400) -> str:
    """把多行输出压缩成一行用于摘要展示，并兜底清除控制字符、截断。"""
    s = _CTRL_RE.sub("", text or "")
    s = _WS_RE.sub(" ", s).strip()
    return s if len(s) <= limit else s[-limit:]


def _pid_is_alive(pid: int | None) -> bool:
    """检查 Windows 进程是否仍存活。"""
    if not pid or pid <= 0:
        return False
    still_active = 259
    query_limited = 0x1000
    handle = ctypes.windll.kernel32.OpenProcess(query_limited, False, pid)
    if not handle:
        return False
    try:
        code = ctypes.c_ulong()
        if not ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return code.value == still_active
    finally:
        ctypes.windll.kernel32.CloseHandle(handle)


def _print_result_block(*, exit_code: int, duration: float, task_id: str,
                        summary: str, extra: dict[str, str] | None = None) -> None:
    """统一打印验收要求的 ExitCode / Summary / Duration（及其它字段）。"""
    print("=" * 60, flush=True)
    print(f"[delegate] ExitCode : {exit_code}", flush=True)
    print(f"[delegate] Duration : {duration:.2f}s", flush=True)
    print(f"[delegate] TaskId   : {task_id}", flush=True)
    print(f"[delegate] Summary  : {_oneline(summary)}", flush=True)
    if extra:
        for k, v in extra.items():
            print(f"[delegate] {k:<8}: {v}", flush=True)
    print("=" * 60, flush=True)


# ---------------------------------------------------------------------- #
# 子进程：真正运行 Worker
# ---------------------------------------------------------------------- #
def run_as_child(args: argparse.Namespace) -> int:
    _constrain_stdio_utf8()
    # 延迟导入，避免 --help 时就要求 pywinpty
    from worker_manager import WorkerManager

    config = Config.from_args(args)
    logger = Logger(config.log_dir, config.history_dir)

    print("=" * 60, flush=True)
    print("[delegate] Agent Runtime —— Claude Code Worker", flush=True)
    print(f"[delegate] project : {config.resolved_project()}", flush=True)
    print(f"[delegate] task    : {config.task}", flush=True)
    print(f"[delegate] pwsh    : {config.pwsh_path}", flush=True)
    print(f"[delegate] claude  : {config.claude_cmd}", flush=True)
    print("=" * 60, flush=True)

    mgr = WorkerManager(config, logger)

    # 登记任务（路径或描述都行）
    task = mgr.task_manager.create_task(config.task)
    hb_stop = threading.Event()
    hb_meta = {
        "pid": os.getpid(),
        "project_dir": config.resolved_project(),
        "task_id": task.task_id,
        "task_path": str(task.task_path),
        "phase": "Running",
        "state": "ChildStarted",
    }
    _write_status(args, logger, **hb_meta, started_at=time.time(), heartbeat_at=time.time())
    threading.Thread(
        target=_heartbeat_loop,
        args=(args, logger, hb_stop, hb_meta),
        name="child-heartbeat",
        daemon=True,
    ).start()
    print(f"[delegate] 任务已登记: {task.task_path}", flush=True)
    print(f"[delegate] 注入提示  : {task.prompt}", flush=True)
    print("-" * 60, flush=True)

    try:
        result = mgr.delegate(task)
    except TimeoutError as e:
        hb_stop.set()
        print(f"\n[delegate] 错误: {e}", flush=True)
        _write_result(args, logger, exit_code=1, error=str(e),
                      task_id=task.task_id, task_path=str(task.task_path),
                      duration=0.0, summary=str(e))
        _write_status(args, logger, **hb_meta, phase="Failed", state="TimeoutError",
                      exit_code=1, heartbeat_at=time.time(), finished_at=time.time())
        return 1
    except Exception as e:
        hb_stop.set()
        print(f"\n[delegate] 异常: {e!r}", flush=True)
        _write_result(args, logger, exit_code=1, error=repr(e),
                      task_id=task.task_id, task_path=str(task.task_path),
                      duration=0.0, summary=repr(e))
        _write_status(args, logger, **hb_meta, phase="Failed", state="Exception",
                      exit_code=1, heartbeat_at=time.time(), finished_at=time.time())
        return 1

    hb_stop.set()
    _print_result_block(
        exit_code=result.exit_code,
        duration=result.duration,
        task_id=result.task_id,
        summary=result.summary,
        extra={"State": result.state.value, "TaskPath": str(result.task_path)},
    )

    _write_result(
        args, logger,
        exit_code=result.exit_code,
        task_id=result.task_id,
        task_path=str(result.task_path),
        duration=result.duration,
        state=result.state.value,
        summary=result.summary,
    )
    _write_status(
        args, logger,
        **hb_meta,
        phase="Finished",
        state=result.state.value,
        exit_code=result.exit_code,
        duration=result.duration,
        summary=result.summary,
        heartbeat_at=time.time(),
        finished_at=time.time(),
    )
    return result.exit_code


def _create_ipc_files() -> tuple[str, str]:
    """创建父子通信用的结果/状态文件路径。"""
    sid = f"{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    result_file = str(Path(tempfile.gettempdir()) / f"agent-runtime-result-{sid}.json")
    status_file = str(Path(tempfile.gettempdir()) / f"agent-runtime-status-{sid}.json")
    if Path(result_file).exists():
        Path(result_file).unlink()
    if Path(status_file).exists():
        Path(status_file).unlink()
    return result_file, status_file


def _create_visible_ipc_files() -> tuple[str, str, str]:
    """创建 visible mode 的结果/状态/返修命令文件路径。"""
    sid = f"{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    result_file = str(Path(tempfile.gettempdir()) / f"agent-runtime-result-{sid}.json")
    status_file = str(Path(tempfile.gettempdir()) / f"agent-runtime-status-{sid}.json")
    command_file = str(Path(tempfile.gettempdir()) / f"agent-runtime-visible-command-{sid}.json")
    for path in (result_file, status_file, command_file):
        p = Path(path)
        if p.exists():
            p.unlink()
    return result_file, status_file, command_file


def _create_visible_run_context(project_dir: str) -> tuple[str, Path]:
    run_id = f"{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    run_dir = (Path(project_dir) / Config().agent_dir / "runs" / run_id).resolve()
    run_dir.mkdir(parents=True, exist_ok=True)
    meta_path = run_dir / "meta.json"
    Logger().write_result(
        meta_path,
        {
            "run_id": run_id,
            "project_dir": project_dir,
            "created_at": time.time(),
        },
    )
    return run_id, run_dir


def _turn_status_file(run_dir: str | Path, turn_index: int) -> Path:
    return Path(run_dir) / f"turn-{turn_index:03d}.status.json"


def _sidecar_completion_ready(status: dict[str, object]) -> bool:
    return _read_valid_active_turn_sidecar(status) is not None


def _review_completion_ready(status: dict[str, object]) -> bool:
    sidecar = _read_valid_active_turn_sidecar(status)
    return bool(sidecar and sidecar.get("phase") == SIDECAR_PHASE_COMPLETED)


def _visible_status_state(status: dict[str, object]) -> str:
    return str(status.get("state", ""))


def _is_waiting_user_approval(status: dict[str, object]) -> bool:
    return _visible_status_state(status) == "WaitingUserApproval"


def _is_waiting_user_input(status: dict[str, object]) -> bool:
    return _visible_status_state(status) == "WaitingUserInput"


def _is_visible_handoff_state(status: dict[str, object]) -> bool:
    return _visible_status_state(status) in _VISIBLE_HANDOFF_STATES


def _read_valid_active_turn_sidecar(status: dict[str, object]) -> dict[str, object] | None:
    turn_status_file = str(status.get("active_turn_status_file", ""))
    active_task_id = str(status.get("active_task_id") or status.get("task_id", ""))
    active_turn_index = int(status.get("active_turn_index", 1) or 1)
    run_id = str(status.get("run_id", ""))
    if not turn_status_file or not active_task_id or not run_id:
        return None
    payload = Logger().read_result(turn_status_file)
    return validate_turn_sidecar(
        payload,
        expected_run_id=run_id,
        expected_task_id=active_task_id,
        expected_turn_index=active_turn_index,
        allowed_phases={SIDECAR_PHASE_CANDIDATE, SIDECAR_PHASE_COMPLETED},
        required_waiting_for="review",
        require_summary=True,
    )


def _build_visible_handoff_summary(
    status: dict[str, object],
    *,
    state: str,
) -> tuple[str, dict[str, str]]:
    task_path = str(status.get("active_task_path") or status.get("task_path", ""))
    extra = {"State": state, "TaskPath": task_path}
    run_id = str(status.get("run_id", ""))
    if run_id:
        extra["RunId"] = run_id
    sidecar_path = str(status.get("active_turn_status_file", ""))
    if sidecar_path:
        extra["Sidecar"] = sidecar_path

    sidecar = _read_valid_active_turn_sidecar(status)
    if sidecar:
        summary = str(sidecar.get("summary", "")).strip()
        artifacts = [str(item).strip() for item in sidecar.get("artifacts", []) if str(item).strip()]
        if artifacts:
            summary = f"{summary} 产物: {', '.join(artifacts)}"
        return summary, extra

    if state == "WaitingUserApproval":
        latest_summary = str(status.get("latest_summary", "")).strip()
        if latest_summary:
            return latest_summary, extra
        return "Claude 正在等待你的批准，visible 会话保持打开，请切回终端选择 1/2/3 等选项继续。", extra

    if state == "WaitingUserInput":
        latest_summary = str(status.get("latest_summary", "")).strip()
        if latest_summary:
            return latest_summary, extra
        return "Claude 正在等待你的回复，visible 会话保持打开，请切回终端继续对话。", extra

    return "Claude 已完成当前任务，正在等待验收，visible 会话保持打开，主会话可继续验收或追加返修指令。", extra


def _read_visible_registry_payload(project_dir: str) -> dict[str, object]:
    logger = Logger()
    return logger.read_result(_visible_registry_file(project_dir)) or {}


def _write_visible_registry_payload(project_dir: str, sessions: list[dict[str, str | float]]) -> None:
    logger = Logger()
    logger.write_result(
        _visible_registry_file(project_dir),
        {
            "project_dir": project_dir,
            "sessions": sessions,
            "updated_at": time.time(),
        },
    )


def _normalize_visible_session(payload: dict[str, object], status: dict[str, object]) -> dict[str, str]:
    session_id = str(payload.get("session_id", "")).strip() or "visible-01"
    return {
        "session_id": session_id,
        "task_id": str(status.get("active_task_id") or status.get("task_id", "")),
        "task_path": str(status.get("active_task_path") or status.get("task_path", "")),
        "status_file": str(payload.get("status_file", "")),
        "command_file": str(payload.get("command_file", "")),
        "run_id": str(payload.get("run_id", "") or status.get("run_id", "")),
        "run_dir": str(payload.get("run_dir", "") or status.get("run_dir", "")),
        "state": str(status.get("state", "")),
    }


def _task_id_from_task_path(task_path: str) -> str:
    match = re.search(r"task-(\d+)\.md$", str(task_path))
    return match.group(1) if match else ""


def _read_visible_sessions(project_dir: str) -> list[dict[str, str]]:
    registry = _read_visible_registry_payload(project_dir)
    logger = Logger()
    raw_sessions = registry.get("sessions")
    if isinstance(raw_sessions, list):
        candidates = raw_sessions
    elif registry.get("status_file"):
        candidates = [registry]
    else:
        return []

    active_sessions: list[dict[str, str]] = []
    persisted_sessions: list[dict[str, str | float]] = []
    changed = False
    for item in candidates:
        if not isinstance(item, dict):
            changed = True
            continue
        status_file = str(item.get("status_file", ""))
        if not status_file:
            changed = True
            continue
        status = logger.read_result(status_file)
        if not status:
            created_at = float(item.get("created_at", 0) or 0)
            age = time.time() - created_at if created_at else float("inf")
            if age <= _CHILD_STARTUP_GRACE:
                normalized = {
                    "session_id": str(item.get("session_id", "")).strip() or "visible-01",
                    "task_id": _task_id_from_task_path(str(item.get("task_path", ""))),
                    "task_path": str(item.get("task_path", "")),
                    "status_file": status_file,
                    "command_file": str(item.get("command_file", "")),
                    "run_id": str(item.get("run_id", "")),
                    "run_dir": str(item.get("run_dir", "")),
                    "state": "Starting",
                }
                active_sessions.append(normalized)
                persisted_sessions.append(
                    {
                        "session_id": normalized["session_id"],
                        "status_file": normalized["status_file"],
                        "command_file": normalized["command_file"],
                        "task_path": normalized["task_path"],
                        "run_id": normalized["run_id"],
                        "run_dir": normalized["run_dir"],
                        "created_at": created_at or time.time(),
                    }
                )
                continue
            changed = True
            continue
        child_pid = int(status.get("pid", 0) or 0)
        heartbeat_at = float(status.get("heartbeat_at", 0) or 0)
        heartbeat_age = time.time() - heartbeat_at if heartbeat_at else float("inf")
        if heartbeat_age > _HEARTBEAT_STALE_TIMEOUT or not _pid_is_alive(child_pid):
            changed = True
            continue
        normalized = _normalize_visible_session(item, status)
        active_sessions.append(normalized)
        persisted_sessions.append(
            {
                "session_id": normalized["session_id"],
                "status_file": normalized["status_file"],
                "command_file": normalized["command_file"],
                "task_path": normalized["task_path"],
                "run_id": normalized["run_id"],
                "run_dir": normalized["run_dir"],
                "created_at": float(item.get("created_at", time.time()) or time.time()),
            }
        )

    if changed or persisted_sessions != candidates:
        if persisted_sessions:
            _write_visible_registry_payload(project_dir, persisted_sessions)
        else:
            logger.delete_result(_visible_registry_file(project_dir))
    return active_sessions


def _upsert_visible_session(
    project_dir: str,
    *,
    session_id: str,
    status_file: str,
    command_file: str,
    task_path: str,
    run_id: str,
    run_dir: str,
) -> None:
    with _acquire_visible_registry_lock(project_dir):
        sessions = _read_visible_registry_payload(project_dir).get("sessions")
        items = list(sessions) if isinstance(sessions, list) else []
        entry = {
            "session_id": session_id,
            "status_file": status_file,
            "command_file": command_file,
            "task_path": task_path,
            "run_id": run_id,
            "run_dir": run_dir,
            "created_at": time.time(),
        }
        updated = False
        for index, item in enumerate(items):
            if isinstance(item, dict) and str(item.get("session_id", "")) == session_id:
                items[index] = entry
                updated = True
                break
        if not updated:
            items.append(entry)
        _write_visible_registry_payload(project_dir, items)


def _reserve_visible_session(
    project_dir: str,
    *,
    requested_session_id: str | None,
    status_file: str,
    command_file: str,
    task_path: str,
    run_id: str,
    run_dir: str,
) -> str | None:
    with _acquire_visible_registry_lock(project_dir):
        sessions = _read_visible_registry_payload(project_dir).get("sessions")
        items = list(sessions) if isinstance(sessions, list) else []
        existing_ids = {
            str(item.get("session_id", "")).strip()
            for item in items
            if isinstance(item, dict) and str(item.get("session_id", "")).strip()
        }
        session_id = str(requested_session_id or "").strip()
        if session_id:
            if session_id in existing_ids:
                return None
        else:
            if len(existing_ids) >= _DEFAULT_MAX_VISIBLE_SESSIONS:
                return None
            for index in range(1, _DEFAULT_MAX_VISIBLE_SESSIONS + 1):
                candidate = f"visible-{index:02d}"
                if candidate not in existing_ids:
                    session_id = candidate
                    break
            if not session_id:
                return None

        items.append(
            {
                "session_id": session_id,
                "status_file": status_file,
                "command_file": command_file,
                "task_path": task_path,
                "run_id": run_id,
                "run_dir": run_dir,
                "created_at": time.time(),
            }
        )
        _write_visible_registry_payload(project_dir, items)
        return session_id


def _remove_visible_session(project_dir: str, session_id: str) -> None:
    with _acquire_visible_registry_lock(project_dir):
        sessions = _read_visible_registry_payload(project_dir).get("sessions")
        items = list(sessions) if isinstance(sessions, list) else []
        remaining = [
            item
            for item in items
            if not (
                isinstance(item, dict)
                and str(item.get("session_id", "")).strip() == session_id
            )
        ]
        if remaining:
            _write_visible_registry_payload(project_dir, remaining)
        else:
            Logger().delete_result(_visible_registry_file(project_dir))


def _find_visible_session(sessions: list[dict[str, str]], session_id: str | None) -> dict[str, str] | None:
    if not session_id:
        return None
    for item in sessions:
        if item.get("session_id") == session_id:
            return item
    return None


def _find_visible_session_by_run_id(sessions: list[dict[str, str]], run_id: str | None) -> dict[str, str] | None:
    if not run_id:
        return None
    for item in sessions:
        if item.get("run_id") == run_id:
            return item
    return None


def _allocate_visible_session_id(sessions: list[dict[str, str]]) -> str:
    existing = {str(item.get("session_id", "")).strip() for item in sessions}
    for index in range(1, _DEFAULT_MAX_VISIBLE_SESSIONS + 1):
        candidate = f"visible-{index:02d}"
        if candidate not in existing:
            return candidate
    return f"visible-{len(existing) + 1:02d}"


def _format_visible_sessions(sessions: list[dict[str, str]]) -> str:
    if not sessions:
        return "（无活动会话）"
    parts = []
    for item in sessions:
        parts.append(
            f"{item.get('session_id', '')}:{item.get('state', '')}:{item.get('task_id', '')}"
        )
    return ", ".join(parts)


def _print_visible_sessions(project_dir: str, sessions: list[dict[str, str]]) -> None:
    print(f"[delegate] project : {project_dir}", flush=True)
    if not sessions:
        print("[delegate] 当前没有活动中的 visible 会话。", flush=True)
        return
    print(f"[delegate] active visible sessions: {len(sessions)}", flush=True)
    for item in sessions:
        print("-" * 60, flush=True)
        print(f"[delegate] session : {item.get('session_id', '')}", flush=True)
        print(f"[delegate] state   : {item.get('state', '')}", flush=True)
        print(f"[delegate] task_id : {item.get('task_id', '')}", flush=True)
        print(f"[delegate] task    : {item.get('task_path', '')}", flush=True)
        print(f"[delegate] run_id  : {item.get('run_id', '')}", flush=True)


def _read_visible_lock(project_dir: str) -> dict[str, str] | None:
    sessions = _read_visible_sessions(project_dir)
    if not sessions:
        return None
    if len(sessions) == 1:
        return sessions[0]
    return None


def _write_visible_lock(
    project_dir: str,
    *,
    status_file: str,
    command_file: str,
    task_path: str,
    run_id: str,
    run_dir: str,
    session_id: str = "visible-01",
) -> None:
    _upsert_visible_session(
        project_dir,
        session_id=session_id,
        status_file=status_file,
        command_file=command_file,
        task_path=task_path,
        run_id=run_id,
        run_dir=run_dir,
    )


def _build_visible_followup_command(task, *, turn_index: int, completion_status_file: str) -> dict[str, str | float | int]:
    return {
        "command_id": f"reuse-{task.task_id}-{int(time.time() * 1000)}-{os.getpid()}",
        "kind": "followup_prompt",
        "task_id": task.task_id,
        "task_path": str(task.task_path),
        "turn_index": turn_index,
        "completion_status_file": completion_status_file,
        "prompt": task.build_followup_prompt(
            completion_status_file,
            run_id=str(Path(completion_status_file).parent.name),
            turn_index=turn_index,
        ),
        "created_at": time.time(),
    }


def _queue_visible_followup(existing: dict[str, str], task) -> tuple[bool, str]:
    logger = Logger()
    command_file = str(existing.get("command_file", ""))
    status_file = str(existing.get("status_file", ""))
    if not command_file:
        return False, "当前 visible 会话缺少返修注入通道，无法复用。"

    status = logger.read_result(status_file) or {}
    state = str(status.get("state", existing.get("state", "")))
    if state in _VISIBLE_REUSE_BLOCKING_STATES:
        return False, f"当前 visible 会话处于 {state}，请先在 Claude 窗口处理后再追加返修指令。"

    pending = logger.read_result(command_file)
    if pending:
        pending_task = str(pending.get("task_path", ""))
        return False, f"当前已有待处理的返修指令，尚未被 visible 会话消费：{pending_task}"

    turn_index = int(status.get("active_turn_index", 1) or 1) + 1
    run_dir = str(existing.get("run_dir", ""))
    if not run_dir:
        return False, "当前 visible 会话缺少 run 目录信息，无法复用。"
    completion_status_file = str(_turn_status_file(run_dir, turn_index))
    command = _build_visible_followup_command(
        task,
        turn_index=turn_index,
        completion_status_file=completion_status_file,
    )
    logger.write_result(command_file, command)
    return True, str(command["command_id"])


def _manually_confirm_visible_completion(project_dir: str, session_id: str | None = None) -> tuple[bool, str]:
    sessions = _read_visible_sessions(project_dir)
    if not sessions:
        return False, "当前项目没有活动中的 visible 会话。"
    existing = _find_visible_session(sessions, session_id)
    if session_id and not existing:
        return False, f"未找到 session_id={session_id} 的活动 visible 会话。"
    if not existing:
        if len(sessions) != 1:
            return False, "当前项目存在多个活动 visible 会话，请通过 --session-id 指定目标会话。"
        existing = sessions[0]
    logger = Logger()
    status_file = str(existing.get("status_file", ""))
    status = logger.read_result(status_file) or {}
    turn_status_file = str(status.get("active_turn_status_file", ""))
    active_task_id = str(status.get("active_task_id") or status.get("task_id", ""))
    active_turn_index = int(status.get("active_turn_index", 1) or 1)
    if not turn_status_file:
        return False, "当前 visible 会话没有可写入的轮次状态文件。"
    logger.write_result(
        turn_status_file,
        build_turn_sidecar_payload(
            run_id=str(existing.get("run_id") or status.get("run_id", "")),
            task_id=active_task_id,
            task_path=str(status.get("active_task_path") or status.get("task_path", "")),
            turn_index=active_turn_index,
            phase=SIDECAR_PHASE_COMPLETED,
            waiting_for="review",
            summary="主会话已手动确认当前 visible 轮次完成，等待验收。",
            artifacts=[],
            written_at=time.time(),
            marker="manual_confirm",
            source="delegate_manual_confirm",
        ),
    )
    status["state"] = "WaitingNextInstruction"
    status["phase"] = "WaitingNextInstruction"
    status["latest_summary"] = "主会话已手动确认当前 visible 轮次完成，等待验收。"
    status["waiting_for"] = "review"
    status["manual_confirmed_at"] = time.time()
    logger.write_result(status_file, status)
    return True, "已将当前 visible 会话标记为等待验收。"


def _wait_for_worker_result(result_file: str, status_file: str) -> int:
    """父进程阻塞等待子进程写出结果，或检测窗口被关闭。"""
    logger = Logger()
    deadline = time.monotonic() + 6 * 3600
    start_at = time.monotonic()
    startup_deadline = time.monotonic() + _CHILD_STARTUP_GRACE
    saw_status = False
    while time.monotonic() < deadline:
        payload = logger.read_result(result_file)
        if payload is not None:
            code = int(payload.get("exit_code", 0))
            _print_result_block(
                exit_code=code,
                duration=float(payload.get("duration", 0)),
                task_id=str(payload.get("task_id", "")),
                summary=str(payload.get("summary", "")),
                extra={"State": str(payload.get("state", "")),
                       "TaskPath": str(payload.get("task_path", ""))},
            )
            logger.delete_result(result_file)
            logger.delete_result(status_file)
            return code
        status = logger.read_result(status_file)
        if status is not None:
            saw_status = True
            child_pid = int(status.get("pid", 0) or 0)
            heartbeat_at = float(status.get("heartbeat_at", 0) or 0)
            heartbeat_age = time.time() - heartbeat_at if heartbeat_at else float("inf")
            state = str(status.get("state", ""))
            task_id = str(status.get("active_task_id") or status.get("task_id", ""))
            task_path = str(status.get("active_task_path") or status.get("task_path", ""))
            if _review_completion_ready(status):
                summary, extra = _build_visible_handoff_summary(status, state="WaitingReview")
                _print_result_block(
                    exit_code=0,
                    duration=time.monotonic() - start_at,
                    task_id=task_id,
                    summary=summary,
                    extra=extra,
                )
                return 0
            if state in _VISIBLE_HANDOFF_STATES:
                summary, extra = _build_visible_handoff_summary(status, state=state)
                _print_result_block(
                    exit_code=0,
                    duration=time.monotonic() - start_at,
                    task_id=task_id,
                    summary=summary,
                    extra=extra,
                )
                return 0
            if not _pid_is_alive(child_pid):
                _print_result_block(
                    exit_code=1,
                    duration=time.monotonic() - start_at,
                    task_id=task_id,
                    summary="Claude Worker 窗口已关闭或子进程异常退出，未产出最终结果。",
                    extra={"State": "Aborted", "TaskPath": task_path},
                )
                logger.delete_result(status_file)
                return 1
            if heartbeat_age > _HEARTBEAT_STALE_TIMEOUT:
                _print_result_block(
                    exit_code=1,
                    duration=time.monotonic() - start_at,
                    task_id=task_id,
                    summary=f"Claude Worker 心跳已中断 {heartbeat_age:.0f}s，请检查任务窗口是否卡死或失去响应。",
                    extra={"State": "HeartbeatLost", "TaskPath": task_path},
                )
                logger.delete_result(status_file)
                return 1
        elif not saw_status and time.monotonic() > startup_deadline:
            _print_result_block(
                exit_code=1,
                duration=time.monotonic() - start_at,
                task_id="",
                summary="Claude Worker 未在预期时间内启动成功，或任务窗口在启动阶段被关闭。",
                extra={"State": "StartupFailed", "TaskPath": ""},
            )
            logger.delete_result(status_file)
            return 1
        time.sleep(0.5)

    print("[delegate] 等待超时（6 小时）。", file=sys.stderr)
    logger.delete_result(status_file)
    return 3


def _wait_for_visible_session_ready(result_file: str, status_file: str) -> int:
    """父进程等待 visible 会话完成启动并交接给主会话继续跟踪。"""
    logger = Logger()
    deadline = time.monotonic() + _CHILD_STARTUP_GRACE
    start_at = time.monotonic()
    saw_status = False
    while time.monotonic() < deadline:
        payload = logger.read_result(result_file)
        if payload is not None:
            code = int(payload.get("exit_code", 0))
            _print_result_block(
                exit_code=code,
                duration=float(payload.get("duration", 0)),
                task_id=str(payload.get("task_id", "")),
                summary=str(payload.get("summary", "")),
                extra={"State": str(payload.get("state", "")),
                       "TaskPath": str(payload.get("task_path", ""))},
            )
            logger.delete_result(result_file)
            logger.delete_result(status_file)
            return code

        status = logger.read_result(status_file)
        if status is None:
            time.sleep(0.5)
            continue

        saw_status = True
        child_pid = int(status.get("pid", 0) or 0)
        claude_pid = int(status.get("claude_pid", 0) or 0)
        heartbeat_at = float(status.get("heartbeat_at", 0) or 0)
        heartbeat_age = time.time() - heartbeat_at if heartbeat_at else float("inf")
        state = _visible_status_state(status)
        prompt_injected_at = float(status.get("prompt_injected_at", 0) or 0)
        task_id = str(status.get("active_task_id") or status.get("task_id", ""))
        task_path = str(status.get("active_task_path") or status.get("task_path", ""))

        if _review_completion_ready(status):
            summary, extra = _build_visible_handoff_summary(status, state="WaitingReview")
            _print_result_block(
                exit_code=0,
                duration=time.monotonic() - start_at,
                task_id=task_id,
                summary=summary,
                extra=extra,
            )
            return 0
        if state in _VISIBLE_HANDOFF_STATES:
            summary, extra = _build_visible_handoff_summary(status, state=state)
            _print_result_block(
                exit_code=0,
                duration=time.monotonic() - start_at,
                task_id=task_id,
                summary=summary,
                extra=extra,
            )
            return 0
        if not _pid_is_alive(child_pid):
            _print_result_block(
                exit_code=1,
                duration=time.monotonic() - start_at,
                task_id=task_id,
                summary="visible Worker 在启动阶段已退出，未能建立可继续跟踪的会话。",
                extra={"State": "Aborted", "TaskPath": task_path},
            )
            logger.delete_result(status_file)
            return 1
        if heartbeat_age > _HEARTBEAT_STALE_TIMEOUT:
            _print_result_block(
                exit_code=1,
                duration=time.monotonic() - start_at,
                task_id=task_id,
                summary=f"visible Worker 启动后心跳已中断 {heartbeat_age:.0f}s，请检查任务窗口是否卡死或失去响应。",
                extra={"State": "HeartbeatLost", "TaskPath": task_path},
            )
            logger.delete_result(status_file)
            return 1
        if (
            state not in _VISIBLE_STARTUP_TRANSIENT_STATES
            and claude_pid > 0
            and prompt_injected_at > 0
        ):
            _print_result_block(
                exit_code=0,
                duration=time.monotonic() - start_at,
                task_id=task_id,
                summary="visible 会话已启动并完成首轮任务注入，主会话可继续跟踪进度。",
                extra={
                    "State": state or "Running",
                    "TaskPath": task_path,
                    "Session": str(status.get("session_id", "")),
                    "RunId": str(status.get("run_id", "")),
                    "PromptInjectedAt": str(prompt_injected_at),
                },
            )
            return 0

        time.sleep(0.5)

    final_status = logger.read_result(status_file) or {}
    final_child_pid = int(final_status.get("pid", 0) or 0)
    final_claude_pid = int(final_status.get("claude_pid", 0) or 0)
    final_prompt_injected_at = float(final_status.get("prompt_injected_at", 0) or 0)
    if (
        saw_status
        and final_prompt_injected_at <= 0
        and _pid_is_alive(final_child_pid)
        and final_claude_pid > 0
    ):
        task_id = str(final_status.get("active_task_id") or final_status.get("task_id", ""))
        task_path = str(final_status.get("active_task_path") or final_status.get("task_path", ""))
        _print_result_block(
            exit_code=2,
            duration=time.monotonic() - start_at,
            task_id=task_id,
            summary=(
                f"visible 会话已打开，但 {_CHILD_STARTUP_GRACE:.0f} 秒内未确认首轮任务注入。"
                "项目可能尚未被 Claude 信任；请关闭该窗口，在项目目录手动运行 claude 完成一次信任，"
                "关闭后重新委托。"
            ),
            extra={
                "State": "PromptNotInjected",
                "TaskPath": task_path,
                "Session": str(final_status.get("session_id", "")),
                "RunId": str(final_status.get("run_id", "")),
            },
        )
        return 2

    _print_result_block(
        exit_code=1,
        duration=time.monotonic() - start_at,
        task_id="",
        summary=(
            "visible 会话未在预期时间内完成启动交接。"
            if saw_status
            else "visible 会话未在预期时间内启动成功，或窗口在启动阶段被关闭。"
        ),
        extra={"State": "StartupFailed", "TaskPath": ""},
    )
    logger.delete_result(status_file)
    return 1


def _print_visible_wait_progress(
    *,
    session_id: str,
    until: str,
    state: str,
    elapsed: float,
    summary: str = "",
    run_id: str = "",
) -> None:
    print(f"[delegate] watch   : session={session_id} state={state} elapsed={elapsed:.0f}s target={until}", flush=True)
    if run_id:
        print(f"[delegate] run_id  : {run_id}", flush=True)
    if summary:
        print(f"[delegate] note    : {_oneline(summary)}", flush=True)


def _build_visible_wait_progress_summary(status: dict[str, object]) -> str:
    state = _visible_status_state(status)
    if _is_visible_handoff_state(status):
        summary, _ = _build_visible_handoff_summary(status, state=state)
        return summary
    if state not in _VISIBLE_STARTUP_TRANSIENT_STATES:
        return str(status.get("latest_summary", "")).strip()
    return ""


def _resolve_visible_wait_target(
    project_dir: str,
    *,
    session_id: str | None,
    run_id: str | None,
) -> tuple[dict[str, str] | None, str]:
    sessions = _read_visible_sessions(project_dir)
    if session_id:
        target = _find_visible_session(sessions, session_id)
        if target:
            return target, ""
        return None, f"未找到 session_id={session_id} 的活动 visible 会话。"
    if run_id:
        target = _find_visible_session_by_run_id(sessions, run_id)
        if target:
            return target, ""
        return None, f"未找到 run_id={run_id} 的活动 visible 会话。"
    if not sessions:
        return None, "当前项目没有活动中的 visible 会话。"
    if len(sessions) > 1:
        return None, "当前项目存在多个活动 visible 会话，请通过 --session-id 或 --run-id 指定目标。"
    return sessions[0], ""


def _wait_target_reached(status: dict[str, object], until: str) -> tuple[bool, str]:
    state = _visible_status_state(status)
    if until == "review":
        return _review_completion_ready(status), "WaitingReview"
    if until == "approval":
        return _is_waiting_user_approval(status), "WaitingUserApproval"
    if until == "input":
        return _is_waiting_user_input(status), "WaitingUserInput"
    if until == "handoff":
        if _review_completion_ready(status):
            return True, "WaitingReview"
        return _is_visible_handoff_state(status), state
    if until == "exit":
        return state in {"Exit", "Aborted", "Failed"}, state
    return False, state


def _wait_for_visible_session(
    project_dir: str,
    *,
    session_id: str | None,
    run_id: str | None,
    until: str,
    timeout_seconds: float,
    poll_interval: float,
) -> int:
    target, message = _resolve_visible_wait_target(project_dir, session_id=session_id, run_id=run_id)
    if not target:
        print(f"[delegate] {message}", flush=True)
        active = _read_visible_sessions(project_dir)
        if active:
            print(f"[delegate] active  : {_format_visible_sessions(active)}", flush=True)
        return 1

    status_file = str(target.get("status_file", ""))
    session = str(target.get("session_id", ""))
    target_run_id = str(target.get("run_id", ""))
    poll = max(0.2, float(poll_interval or 0.0))
    timeout = float(timeout_seconds or 0.0)
    deadline = time.monotonic() + timeout if timeout > 0 else None
    start_at = time.monotonic()
    logger = Logger()
    startup_deadline = time.monotonic() + _CHILD_STARTUP_GRACE
    saw_status = False
    last_progress_key = ""
    status: dict[str, object] | None = None

    print(f"[delegate] 等待 visible 会话达到目标状态：{until}", flush=True)
    print(f"[delegate] project : {project_dir}", flush=True)
    print(f"[delegate] session : {session}", flush=True)
    if target_run_id:
        print(f"[delegate] run_id  : {target_run_id}", flush=True)

    while deadline is None or time.monotonic() < deadline:
        status = logger.read_result(status_file)
        elapsed = time.monotonic() - start_at
        if status is None:
            if not saw_status and time.monotonic() <= startup_deadline:
                time.sleep(poll)
                continue
            _print_result_block(
                exit_code=1,
                duration=elapsed,
                task_id="",
                summary="目标 visible 会话的状态文件已不可读，无法继续跟踪。",
                extra={"State": "StatusMissing", "TaskPath": ""},
            )
            return 1

        saw_status = True
        state = str(status.get("state", ""))
        task_id = str(status.get("active_task_id") or status.get("task_id", ""))
        task_path = str(status.get("active_task_path") or status.get("task_path", ""))
        child_pid = int(status.get("pid", 0) or 0)
        heartbeat_at = float(status.get("heartbeat_at", 0) or 0)
        heartbeat_age = time.time() - heartbeat_at if heartbeat_at else float("inf")

        reached, display_state = _wait_target_reached(status, until)
        if reached:
            if display_state == "WaitingReview":
                summary, extra = _build_visible_handoff_summary(status, state="WaitingReview")
                _print_result_block(
                    exit_code=0,
                    duration=elapsed,
                    task_id=task_id,
                    summary=summary,
                    extra=extra,
                )
                return 0
            if until in {"approval", "input", "handoff"}:
                summary, extra = _build_visible_handoff_summary(status, state=display_state)
                _print_result_block(
                    exit_code=0,
                    duration=elapsed,
                    task_id=task_id,
                    summary=summary,
                    extra=extra,
                )
                return 0
            summary = str(status.get("summary", "") or status.get("latest_summary", "")).strip()
            _print_result_block(
                exit_code=int(status.get("exit_code", 0) or 0),
                duration=elapsed,
                task_id=task_id,
                summary=summary or "visible 会话已退出。",
                extra={"State": display_state or state, "TaskPath": task_path},
            )
            return int(status.get("exit_code", 0) or 0)

        progress_summary = _build_visible_wait_progress_summary(status)
        progress_key = f"{state}|{progress_summary}"
        if progress_key != last_progress_key:
            _print_visible_wait_progress(
                session_id=session,
                until=until,
                state=state or "Unknown",
                elapsed=elapsed,
                summary=progress_summary,
                run_id=str(status.get("run_id", "") or target_run_id),
            )
            last_progress_key = progress_key

        if until != "review" and _sidecar_completion_ready(status):
            summary, extra = _build_visible_handoff_summary(status, state="WaitingReview")
            _print_result_block(
                exit_code=0,
                duration=elapsed,
                task_id=task_id,
                summary=summary,
                extra=extra,
            )
            return 0
        if not _pid_is_alive(child_pid):
            _print_result_block(
                exit_code=1,
                duration=elapsed,
                task_id=task_id,
                summary="目标 visible 会话已退出，但尚未观察到最终完成 sidecar。",
                extra={"State": "Aborted", "TaskPath": task_path},
            )
            return 1
        if heartbeat_age > _HEARTBEAT_STALE_TIMEOUT:
            _print_result_block(
                exit_code=1,
                duration=elapsed,
                task_id=task_id,
                summary=f"目标 visible 会话心跳已中断 {heartbeat_age:.0f}s，请检查任务窗口是否卡死或失去响应。",
                extra={"State": "HeartbeatLost", "TaskPath": task_path},
            )
            return 1

        time.sleep(poll)

    last_state = str(status.get("state", "")) if isinstance(status, dict) else ""
    _print_result_block(
        exit_code=3,
        duration=time.monotonic() - start_at,
        task_id=str(status.get("active_task_id") or status.get("task_id", "")) if isinstance(status, dict) else "",
        summary=f"等待 visible 会话超时，目标状态为 {until}，最后观测到的状态为 {last_state or 'Unknown'}。",
        extra={"State": "Timeout", "TaskPath": str(status.get('active_task_path') or status.get('task_path', '')) if isinstance(status, dict) else ""},
    )
    return 3


def _write_result(args: argparse.Namespace, logger: Logger, *, exit_code: int, **extra) -> None:
    """把结果（含 Summary）写到 --result-file，供父进程读取。"""
    if not args.result_file:
        return
    logger.write_result(args.result_file, {"exit_code": exit_code, **extra})


def _write_status(args: argparse.Namespace, logger: Logger, **payload) -> None:
    """把子进程当前状态/心跳写到 --status-file，供父进程感知异常关闭。"""
    if not args.status_file:
        return
    logger.write_result(args.status_file, payload)


def _heartbeat_loop(
    args: argparse.Namespace,
    logger: Logger,
    stop_evt: threading.Event,
    meta: dict[str, str | int],
) -> None:
    while not stop_evt.wait(_HEARTBEAT_INTERVAL):
        _write_status(args, logger, **meta, heartbeat_at=time.time())


# ---------------------------------------------------------------------- #
# 父进程：新开 Windows Terminal 标签页，并等待子进程结果
# ---------------------------------------------------------------------- #
def relaunch_in_new_tab(args: argparse.Namespace) -> int:
    """在新 Windows Terminal 标签页里启动子进程，父进程阻塞等待结果。"""
    wt = shutil.which("wt.exe")
    if not wt:
        print("[delegate] 未找到 wt.exe，无法新开标签页。请改用 --no-new-tab。", file=sys.stderr)
        return 2

    py = sys.executable or "python"
    delegate_abs = str(Path(__file__).resolve())
    project_resolved = str(Path(args.project).resolve())
    result_file, status_file = _create_ipc_files()

    # 子进程参数
    child_argv = [
        py, delegate_abs,
        "--task", args.task,
        "--project", args.project,
        "--mode", args.mode,
        "--pwsh", args.pwsh,
        "--claude", args.claude,
        "--ready-timeout", str(args.ready_timeout),
        "--completion-idle", str(args.completion_idle),
    ]
    if args.no_auto_exit:
        child_argv.append("--no-auto-exit")
    child_argv += ["--child", "--result-file", result_file, "--status-file", status_file]

    # 用 pwsh -EncodedCommand 承载子进程命令，彻底规避路径含空格/中文的转义问题
    cmd_line = "& " + subprocess.list2cmdline(child_argv)
    encoded = base64.b64encode(cmd_line.encode("utf-16-le")).decode("ascii")

    title = f"Claude Worker: {Path(project_resolved).name}"
    wt_argv = [
        wt, "new-tab",
        "--title", title,
        "--startingDirectory", project_resolved,
        "pwsh", "-NoExit", "-EncodedCommand", encoded,
    ]

    print("[delegate] 正在打开新的 Windows Terminal 标签页 ...", flush=True)
    print(f"[delegate] project : {project_resolved}", flush=True)
    print(f"[delegate] task    : {args.task}", flush=True)
    try:
        subprocess.Popen(wt_argv, close_fds=True)
    except Exception as e:
        print(f"[delegate] 启动 wt.exe 失败: {e!r}", file=sys.stderr)
        return 2

    # 父进程阻塞等待子进程写出结果（最长 6 小时）
    print("[delegate] 等待 Claude Worker 完成（可在新标签页中查看完整过程）...", flush=True)
    return _wait_for_worker_result(result_file, status_file)


def launch_visible_mode(args: argparse.Namespace) -> int:
    """visible mode：真实终端直连 Claude。"""
    py = sys.executable or "python"
    project_resolved = str(Path(args.project).resolve())
    sessions = _read_visible_sessions(project_resolved)
    task_manager = TaskManager(Config.from_args(args).tasks_dir)
    target_session = _find_visible_session(sessions, args.session_id)
    if target_session:
        task = task_manager.create_task(args.task)
        ok, message = _queue_visible_followup(target_session, task)
        if not ok:
            print("[delegate] 已检测到现有 visible mode 会话，但当前无法安全复用。", flush=True)
            print(f"[delegate] session : {target_session.get('session_id', '')}", flush=True)
            print(f"[delegate] state   : {target_session.get('state', '')}", flush=True)
            print(f"[delegate] task_id : {target_session.get('task_id', '')}", flush=True)
            print(f"[delegate] task    : {target_session.get('task_path', '')}", flush=True)
            print(f"[delegate] reason  : {message}", flush=True)
            return 1
        print("[delegate] 已命中指定 visible 会话，并排队追加 followup。", flush=True)
        print(f"[delegate] session : {target_session.get('session_id', '')}", flush=True)
        print(f"[delegate] state   : {target_session.get('state', '')}", flush=True)
        print(f"[delegate] task_id : {target_session.get('task_id', '')}", flush=True)
        print(f"[delegate] active  : {target_session.get('task_path', '')}", flush=True)
        print(f"[delegate] followup: {task.task_path}", flush=True)
        print(f"[delegate] command : {message}", flush=True)
        return 0

    if len(sessions) >= _DEFAULT_MAX_VISIBLE_SESSIONS:
        print("[delegate] 当前项目的活动 visible 会话已达到上限，无法继续新建。", flush=True)
        print(f"[delegate] active  : {_format_visible_sessions(sessions)}", flush=True)
        if args.session_id:
            print(f"[delegate] reason  : 未找到 session_id={args.session_id}，且当前已达到 { _DEFAULT_MAX_VISIBLE_SESSIONS } 个活动会话上限。", flush=True)
        else:
            print(f"[delegate] reason  : 请通过 --session-id 继续向既有会话 followup，或先关闭/完成一个旧会话。", flush=True)
        return 1

    visible_worker_abs = str(Path(__file__).with_name("visible_worker.py").resolve())
    task = task_manager.create_task(args.task)
    result_file, status_file, command_file = _create_visible_ipc_files()
    run_id, run_dir = _create_visible_run_context(project_resolved)
    session_id = _reserve_visible_session(
        project_resolved,
        requested_session_id=args.session_id,
        status_file=status_file,
        command_file=command_file,
        task_path=str(task.task_path),
        run_id=run_id,
        run_dir=str(run_dir),
    )
    if not session_id:
        print("[delegate] 当前项目的活动 visible 会话已达到上限，无法继续新建。", flush=True)
        refreshed = _read_visible_sessions(project_resolved)
        print(f"[delegate] active  : {_format_visible_sessions(refreshed)}", flush=True)
        if args.session_id:
            print(f"[delegate] reason  : session_id={args.session_id} 已存在，或当前已达到 { _DEFAULT_MAX_VISIBLE_SESSIONS } 个活动会话上限。", flush=True)
        else:
            print(f"[delegate] reason  : 请通过 --session-id 继续向既有会话 followup，或先关闭/完成一个旧会话。", flush=True)
        return 1
    completion_status_file = str(_turn_status_file(run_dir, 1))
    workspace_trusted, trust_message = _workspace_is_trusted(project_resolved)
    print(f"[delegate] workspace trust: {trust_message}", flush=True)
    if os.path.isdir(project_resolved):
        permissions_configured, permissions_message = _configure_claude_auto_permissions()
        prefix = "[delegate] Claude permissions: "
        print(prefix + permissions_message, flush=True)
        if not permissions_configured:
            print("[delegate] 将保留 Claude 当前权限策略；未覆盖已有 settings.json。", flush=True)
    effort, effort_reasons = _select_claude_effort(task.content, args.claude_effort)
    claude_command = _claude_command_with_effort(args.claude, effort)
    print(f"[delegate] Claude effort: {effort}（{'；'.join(effort_reasons)}）", flush=True)

    worker_argv = [
        py, visible_worker_abs,
        "--task-file", str(task.task_path),
        "--project", project_resolved,
        "--session-id", session_id,
        "--run-id", run_id,
        "--run-dir", str(run_dir),
        "--turn-index", "1",
        "--completion-status-file", completion_status_file,
        "--claude", claude_command,
        "--startup-delay", str(args.visible_startup_delay),
        "--detect-window", str(args.visible_detect_window),
        "--result-file", result_file,
        "--status-file", status_file,
        "--command-file", command_file,
    ]
    if not workspace_trusted:
        worker_argv.append("--wait-for-workspace-trust")

    if args.no_new_tab:
        from visible_worker import main as visible_main

        exit_code = visible_main(worker_argv[2:])
        if exit_code != 0:
            _remove_visible_session(project_resolved, session_id)
        return exit_code

    wt = shutil.which("wt.exe")
    if not wt:
        print("[delegate] 未找到 wt.exe，无法启动 visible mode。请改用 --no-new-tab。", file=sys.stderr)
        return 2

    cmd_line = "& " + subprocess.list2cmdline(worker_argv)
    encoded = base64.b64encode(cmd_line.encode("utf-16-le")).decode("ascii")
    title = f"Claude Visible [{session_id}]: {Path(project_resolved).name}"
    wt_argv = [
        wt, "new-tab",
        "--title", title,
        "--startingDirectory", project_resolved,
        "pwsh", "-NoExit", "-EncodedCommand", encoded,
    ]

    print("[delegate] 正在打开 visible mode 的 Windows Terminal 标签页 ...", flush=True)
    print(f"[delegate] project : {project_resolved}", flush=True)
    print(f"[delegate] session : {session_id}", flush=True)
    print(f"[delegate] task    : {args.task}", flush=True)
    print(f"[delegate] taskfile : {task.task_path}", flush=True)
    try:
        subprocess.Popen(wt_argv, close_fds=True)
    except Exception as e:
        _remove_visible_session(project_resolved, session_id)
        print(f"[delegate] 启动 wt.exe 失败: {e!r}", file=sys.stderr)
        return 2

    if args.visible_wait == "handoff":
        print("[delegate] 等待 visible Worker 进入可交接状态（可在新标签页中直接操作 Claude）...", flush=True)
        return _wait_for_worker_result(result_file, status_file)

    print("[delegate] 等待 visible 会话稳定启动并交接（后续进度请通过会话状态跟踪）...", flush=True)
    return _wait_for_visible_session_ready(result_file, status_file)


# ---------------------------------------------------------------------- #
# main
# ---------------------------------------------------------------------- #
def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.list_visible_sessions:
        project = Path(args.project).resolve()
        _print_visible_sessions(str(project), _read_visible_sessions(str(project)))
        return 0

    if args.wait_visible_session:
        project = Path(args.project).resolve()
        return _wait_for_visible_session(
            str(project),
            session_id=args.session_id,
            run_id=args.run_id,
            until=args.wait_until,
            timeout_seconds=args.wait_timeout,
            poll_interval=args.wait_poll_interval,
        )

    if args.confirm_visible_complete:
        project = Path(args.project).resolve()
        ok, message = _manually_confirm_visible_completion(str(project), args.session_id)
        print(f"[delegate] {message}", flush=True)
        return 0 if ok else 1

    if not args.task:
        print("[delegate] 错误: 缺少 --task。", file=sys.stderr)
        return 2

    # 前置校验：工作目录必须存在，否则 wt.exe 开新标签页会报
    # 0x8007010b（目录名无效）这种晦涩错误。
    project = Path(args.project).resolve()
    if not project.is_dir():
        print(f"[delegate] 错误:工作目录不存在: {project}", file=sys.stderr)
        print("[delegate] --project 必须指向一个已存在的目录。"
              "例如:--project . 或 --project E:/your/real/project", file=sys.stderr)
        return 2

    if args.child:
        return run_as_child(args)

    if args.mode == "visible":
        return launch_visible_mode(args)

    if args.no_new_tab:
        # 直接在当前终端运行（用于测试或已经在合适终端里时）
        args.child = True
        return run_as_child(args)

    return relaunch_in_new_tab(args)


if __name__ == "__main__":
    sys.exit(main())
