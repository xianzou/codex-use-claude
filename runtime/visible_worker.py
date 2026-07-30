"""visible_worker.py

visible mode Worker。直接运行在真实 Windows Terminal 中，不再经过 ConPTY 转发。

Phase 1 目标：
  1. 切换到指定项目目录
  2. 直接启动 Claude，让其自己渲染 TUI
  3. 写入 heartbeat / status / result，便于父进程感知窗口关闭或正常退出

本阶段不负责：
  - 自动注入任务
  - approval 检测与通知
  - 自动完成判定
"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import shlex
import shutil
import subprocess
import threading
import time
from pathlib import Path
from ctypes import wintypes

from logger import Logger
from task_manager import TaskManager
from visible_protocol import (
    SIDECAR_PHASE_CANDIDATE,
    SIDECAR_PHASE_COMPLETED,
    build_turn_sidecar_payload,
    validate_turn_sidecar,
)

_HEARTBEAT_INTERVAL = 3.0
_STATE_POLL_INTERVAL = 1.5
_STD_INPUT_HANDLE = -10
_KEY_EVENT = 0x0001
_VK_RETURN = 0x0D
_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_FILE_SHARE_READ = 0x00000001
_FILE_SHARE_WRITE = 0x00000002
_OPEN_EXISTING = 3
_PROMPT_SUBMIT_DELAY = 0.6
_PROMPT_RETRY_DELAY = 1.2
_CONSOLE_TAIL_LINES = 24
_REUSE_COMMAND_POLL_INTERVAL = 1.0
_NOTIFY_BALLOON_MS = 12000
_NOTIFY_PROCESS_HOLD_SECONDS = 12
_REMINDER_THROTTLE_SECONDS = 60.0
_RUNNING_STALL_WARNING_SECONDS = 60.0
_WAITING_APPROVAL_REMINDER_SECONDS = 30.0
_WAITING_USER_INPUT_REMINDER_SECONDS = 45.0
_APPROVAL_PATTERNS = (
    "manual approval required",
    "this command requires approval",
    "do you want to proceed?",
    "do you want to create ",
    "do you want to edit ",
    "do you want to delete ",
    "do you want to read ",
    "1. yes",
    "2. no",
)
_LOGIN_PATTERNS = (
    "run /login",
    "please login",
    "log in to continue",
    "sign in to continue",
    "authenticate",
)
_STARTUP_PATTERNS = (
    "welcome back!",
    "tips for getting started",
    "what's new",
)
_WORK_PATTERNS = (
    "thought for",
    "worked for",
    "baked for",
    "read 1 file",
    "reading ",
    "write(",
    "edit(",
    "running ",
    "esc to interrupt",
)
_LIVE_ACTIVITY_PATTERNS = (
    "thinking for",
    "esc to interrupt",
    "searching for",
    "searching…",
    "searching...",
    "cultivating",
    "slithering",
    "running ",
    "reading ",
)
_PROMPT_ECHO_PATTERNS = (
    "请在最后明确输出",
    "完成本轮任务后",
    "完成本轮返修后",
    "内容必须包含 phase='candidate_completed'",
    "内容必须包含 phase=\"candidate_completed\"",
)
_INPUT_PROMPT_PATTERNS = (
    "? for shortcuts",
    "manual mode on",
    "accept edits on",
    "auto mode on",
)
_INTERACTIVE_MENU_PATTERNS = (
    "enter to select",
    "type something.",
    "chat about this",
    "esc to cancel",
)
_APPROVAL_MENU_PATTERNS = (
    "esc to cancel",
    "tab to amend",
    "ctrl+e to explain",
)
_APPROVAL_ACTION_PATTERNS = (
    "read file",
    "create file",
    "edit file",
    "delete file",
    "bash command",
    "write(",
    "read(",
    "edit(",
)
_PROMPT_CURSOR_MARKERS = (">", "❯", "›")
_STATE_RUNNING = "Running"
_STATE_INJECTING_FOLLOWUP = "InjectingFollowupPrompt"
_STATE_WAITING_NEXT_INSTRUCTION = "WaitingNextInstruction"
_STATE_WAITING_USER_INPUT = "WaitingUserInput"
_STATE_WAITING_APPROVAL = "WaitingUserApproval"
_STATE_WAITING_LOGIN = "WaitingLogin"
_STATE_WAITING_STARTUP = "WaitingStartupConfirm"
_STATE_WAITING_WORKSPACE_TRUST = "WaitingWorkspaceTrust"
_NOTIFY_TITLES = {
    _STATE_WAITING_NEXT_INSTRUCTION: "Claude 已完成，等待验收",
    _STATE_WAITING_USER_INPUT: "Claude 等待回复",
    _STATE_WAITING_APPROVAL: "Claude 等待批准",
    _STATE_WAITING_LOGIN: "Claude 等待登录",
    _STATE_WAITING_STARTUP: "Claude 等待启动确认",
    _STATE_WAITING_WORKSPACE_TRUST: "Claude 等待工作区信任",
}
_WARNING_TITLES = {
    "RunningStalled": "Claude 可能已停滞",
    _STATE_WAITING_APPROVAL: "Claude 仍在等待批准",
    _STATE_WAITING_USER_INPUT: "Claude 仍在等待回复",
}
_TASK_COMPLETED_PATTERNS = (
    "此轮任务已完成，等待验收",
    "任务已完成",
)
_NEXT_INSTRUCTION_PATTERNS = (
    "等待下一条指令",
    "waiting for the next instruction",
    "waiting for the next command",
    "等待验收",
)
_WAITING_USER_INPUT_PATTERNS = (
    "请问",
    "请确认",
    "请提供",
    "请告诉我",
    "请说明",
    "请补充",
    "是否继续",
    "你希望",
    "你想要",
    "是否要",
    "能否确认",
    "方便说明",
    "请选择",
    "需要你确认",
    "需要你回复",
    "could you clarify",
    "which file should i",
    "which one",
    "what should i",
    "what would you like",
    "how would you like",
    "before i continue",
    "do you want me to",
)


class _CharUnion(ctypes.Union):
    _fields_ = [("UnicodeChar", wintypes.WCHAR), ("AsciiChar", ctypes.c_char)]


class _KeyEventRecord(ctypes.Structure):
    _fields_ = [
        ("bKeyDown", wintypes.BOOL),
        ("wRepeatCount", wintypes.WORD),
        ("wVirtualKeyCode", wintypes.WORD),
        ("wVirtualScanCode", wintypes.WORD),
        ("uChar", _CharUnion),
        ("dwControlKeyState", wintypes.DWORD),
    ]


class _EventUnion(ctypes.Union):
    _fields_ = [("KeyEvent", _KeyEventRecord)]


class _InputRecord(ctypes.Structure):
    _fields_ = [("EventType", wintypes.WORD), ("Event", _EventUnion)]


class _Coord(ctypes.Structure):
    _fields_ = [("X", wintypes.SHORT), ("Y", wintypes.SHORT)]


class _SmallRect(ctypes.Structure):
    _fields_ = [
        ("Left", wintypes.SHORT),
        ("Top", wintypes.SHORT),
        ("Right", wintypes.SHORT),
        ("Bottom", wintypes.SHORT),
    ]


class _ConsoleScreenBufferInfo(ctypes.Structure):
    _fields_ = [
        ("dwSize", _Coord),
        ("dwCursorPosition", _Coord),
        ("wAttributes", wintypes.WORD),
        ("srWindow", _SmallRect),
        ("dwMaximumWindowSize", _Coord),
    ]


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="visible_worker",
        description="Agent Runtime visible mode worker",
    )
    p.add_argument("--task-file", required=True, help="已登记的 task.md 路径")
    p.add_argument("--project", required=True, help="Claude 工作目录")
    p.add_argument("--session-id", required=True, help="当前 visible 会话标识")
    p.add_argument("--run-id", required=True, help="当前 visible run 的唯一标识")
    p.add_argument("--run-dir", required=True, help="当前 visible run 的目录")
    p.add_argument("--turn-index", type=int, required=True, help="当前轮次编号，从 1 开始")
    p.add_argument("--completion-status-file", required=True, help="当前轮次完成后要写入的小状态文件路径")
    p.add_argument("--claude", default="claude", help="Claude Code 命令（默认 claude）")
    p.add_argument("--startup-delay", type=float, default=8.0, help="等待 Claude 输入框稳定的秒数")
    p.add_argument("--detect-window", type=float, default=20.0, help="启动后保留状态检测的秒数")
    p.add_argument(
        "--wait-for-workspace-trust",
        action="store_true",
        help="（内部）新项目等待用户完成 Claude 工作区信任后再注入首轮任务",
    )
    p.add_argument("--result-file", required=True, help="结果文件路径")
    p.add_argument("--status-file", required=True, help="状态文件路径")
    p.add_argument("--command-file", required=True, help="返修阶段复用同一 visible 会话的命令文件路径")
    return p


def _write_status(logger: Logger, status_file: str, **payload) -> None:
    logger.write_result(status_file, payload)


def _write_result(logger: Logger, result_file: str, **payload) -> None:
    logger.write_result(result_file, payload)


def _merge_status(meta: dict[str, str | int], **extra) -> dict[str, str | int | float]:
    payload: dict[str, str | int | float] = dict(meta)
    payload.update(extra)
    return payload


def _heartbeat_loop(
    logger: Logger,
    status_file: str,
    stop_evt: threading.Event,
    meta: dict[str, str | int],
) -> None:
    while not stop_evt.wait(_HEARTBEAT_INTERVAL):
        _write_status(logger, status_file, **meta, heartbeat_at=time.time())


def _parse_command(command: str) -> list[str]:
    parts = shlex.split(command, posix=False)
    if not parts:
        raise ValueError("Claude 命令为空")
    executable = parts[0]
    resolved = shutil.which(executable)
    if resolved:
        parts[0] = resolved
    return parts


def _normalize_console_text(text: str) -> str:
    lines = [line.replace("\u00a0", " ").rstrip() for line in text.splitlines()]
    return "\n".join(lines).strip().lower()


def _classify_console_state(
    text: str,
    *,
    injected_at: float | None,
    now: float,
    detect_workspace_trust: bool = True,
) -> str | None:
    tail = _normalize_console_text(text)
    if not tail:
        return None
    if detect_workspace_trust and _looks_like_workspace_trust(tail):
        return _STATE_WAITING_WORKSPACE_TRUST
    if _looks_like_waiting_for_approval(tail):
        return _STATE_WAITING_APPROVAL
    if any(pattern in tail for pattern in _LOGIN_PATTERNS):
        return _STATE_WAITING_LOGIN
    if _looks_like_waiting_for_next_instruction(tail):
        return _STATE_WAITING_NEXT_INSTRUCTION
    if _looks_like_waiting_for_user_input(tail):
        return _STATE_WAITING_USER_INPUT
    if injected_at and (now - injected_at) > 4.0:
        has_startup = any(pattern in tail for pattern in _STARTUP_PATTERNS)
        has_work = any(pattern in tail for pattern in _WORK_PATTERNS)
        if has_startup and not has_work:
            return _STATE_WAITING_STARTUP
    return None


def _looks_like_workspace_trust(text: str) -> bool:
    """严格识别 Claude 首次打开目录时的信任工作区界面。"""
    tail = _normalize_console_text(text)
    if not tail:
        return False
    return bool(
        "accessing workspace:" in tail
        and "quick safety check:" in tail
        and "yes, i trust this folder" in tail
        and ("no, exit" in tail or "enter to confirm" in tail)
    )


def _looks_like_waiting_for_approval(text: str) -> bool:
    tail = _normalize_console_text(text)
    if not tail:
        return False
    if any(pattern in tail for pattern in _APPROVAL_PATTERNS):
        return True
    focus_lines = [line.strip() for line in tail.splitlines() if line.strip()]
    focus_tail = "\n".join(focus_lines[-14:])
    has_question = (
        "do you want to " in focus_tail
        or "requires approval" in focus_tail
        or "explicit approval" in focus_tail
    )
    has_menu = any(pattern in focus_tail for pattern in _APPROVAL_MENU_PATTERNS)
    has_yes_option = any("1. yes" in line for line in focus_lines[-8:])
    has_no_option = any(
        line.startswith("2. no")
        or line.startswith("3. no")
        or line == "no"
        for line in focus_lines[-8:]
    )
    has_action = any(pattern in focus_tail for pattern in _APPROVAL_ACTION_PATTERNS)
    return bool((has_question and has_menu and has_yes_option) or (has_action and has_menu and has_yes_option and has_no_option))


def _looks_like_prompt_still_waiting(text: str, prompt: str) -> bool:
    tail = _normalize_console_text(text)
    prompt_prefix = _normalize_console_text(prompt)[:48]
    has_work = any(pattern in tail for pattern in _WORK_PATTERNS)
    has_approval = any(pattern in tail for pattern in _APPROVAL_PATTERNS)
    has_input_prompt = any(pattern in tail for pattern in _INPUT_PROMPT_PATTERNS)
    return bool(prompt_prefix and prompt_prefix in tail and has_input_prompt and not has_work and not has_approval)


def _looks_like_waiting_for_next_instruction(text: str) -> bool:
    tail = _normalize_console_text(text)
    if not tail:
        return False
    focus_lines = [line.strip() for line in tail.splitlines() if line.strip()]
    focus_tail = "\n".join(focus_lines[-12:])
    has_input_prompt = any(pattern in focus_tail for pattern in _INPUT_PROMPT_PATTERNS)
    has_next_instruction = any(pattern in focus_tail for pattern in _NEXT_INSTRUCTION_PATTERNS)
    has_completed_marker = any(pattern in focus_tail for pattern in _TASK_COMPLETED_PATTERNS)
    has_prompt_cursor = any(
        any(marker in line for marker in _PROMPT_CURSOR_MARKERS)
        for line in focus_lines[-4:]
    )
    has_live_activity = any(pattern in focus_tail for pattern in _LIVE_ACTIVITY_PATTERNS)
    has_prompt_echo = any(pattern in focus_tail for pattern in _PROMPT_ECHO_PATTERNS)
    return bool(
        has_input_prompt
        and has_prompt_cursor
        and (has_completed_marker or has_next_instruction)
        and not has_live_activity
        and not has_prompt_echo
    )


def _looks_like_waiting_for_user_input(text: str) -> bool:
    tail = _normalize_console_text(text)
    if not tail:
        return False
    focus_lines = [line.strip() for line in tail.splitlines() if line.strip()]
    focus_tail = "\n".join(focus_lines[-12:])
    has_input_prompt = any(pattern in focus_tail for pattern in _INPUT_PROMPT_PATTERNS)
    has_interactive_menu = any(pattern in focus_tail for pattern in _INTERACTIVE_MENU_PATTERNS)
    has_prompt_cursor = any(
        any(marker in line for marker in _PROMPT_CURSOR_MARKERS)
        for line in focus_lines[-4:]
    )
    has_waiting_question = any(pattern in focus_tail for pattern in _WAITING_USER_INPUT_PATTERNS)
    has_question_structure = any(
        line.endswith("?")
        or line.endswith("？")
        or line.startswith("which ")
        or line.startswith("what ")
        or line.startswith("how ")
        for line in focus_lines[-6:]
    )
    has_live_activity = any(pattern in focus_tail for pattern in _LIVE_ACTIVITY_PATTERNS)
    has_completed_marker = any(pattern in focus_tail for pattern in _TASK_COMPLETED_PATTERNS)
    return bool(
        ((has_input_prompt and has_prompt_cursor) or has_interactive_menu)
        and (has_waiting_question or has_question_structure)
        and not has_live_activity
        and not has_completed_marker
    )


def _can_inject_reuse_prompt(text: str) -> bool:
    return _looks_like_waiting_for_next_instruction(text)


def _looks_like_initial_prompt_ready(text: str) -> bool:
    """判断首次信任完成后是否出现可安全输入任务的 Claude 输入框。"""
    tail = _normalize_console_text(text)
    if not tail or _looks_like_workspace_trust(tail):
        return False
    focus_lines = [line.strip() for line in tail.splitlines() if line.strip()]
    focus_tail = "\n".join(focus_lines[-14:])
    has_input_prompt = any(pattern in focus_tail for pattern in _INPUT_PROMPT_PATTERNS)
    has_prompt_cursor = any(
        line == marker or line.startswith(marker + " ") or line.startswith(marker + "\t")
        for line in focus_lines[-5:]
        for marker in _PROMPT_CURSOR_MARKERS
    )
    has_blocker = (
        _looks_like_waiting_for_approval(focus_tail)
        or any(pattern in focus_tail for pattern in _LOGIN_PATTERNS)
        or any(pattern in focus_tail for pattern in _INTERACTIVE_MENU_PATTERNS)
        or any(pattern in focus_tail for pattern in _LIVE_ACTIVITY_PATTERNS)
        or any(pattern in focus_tail for pattern in _PROMPT_ECHO_PATTERNS)
    )
    return bool(has_input_prompt and has_prompt_cursor and not has_blocker)


def _make_key_record(char: str, *, key_down: bool, vk_code: int = 0) -> _InputRecord:
    record = _InputRecord()
    record.EventType = _KEY_EVENT
    record.Event.KeyEvent.bKeyDown = 1 if key_down else 0
    record.Event.KeyEvent.wRepeatCount = 1
    record.Event.KeyEvent.wVirtualKeyCode = vk_code
    record.Event.KeyEvent.wVirtualScanCode = 0
    record.Event.KeyEvent.uChar.UnicodeChar = char
    record.Event.KeyEvent.dwControlKeyState = 0
    return record


def _open_console_input_handle():
    kernel32 = ctypes.windll.kernel32
    should_close = True
    handle = kernel32.CreateFileW(
        "CONIN$",
        _GENERIC_READ | _GENERIC_WRITE,
        _FILE_SHARE_READ | _FILE_SHARE_WRITE,
        None,
        _OPEN_EXISTING,
        0,
        None,
    )
    if handle in (0, -1):
        std_handle = kernel32.GetStdHandle(_STD_INPUT_HANDLE)
        handle = std_handle
        should_close = False
    if handle in (0, -1):
        raise OSError("无法获取控制台输入句柄")
    return kernel32, handle, should_close


def _write_console_records(records: list[_InputRecord]) -> None:
    kernel32, handle, should_close = _open_console_input_handle()

    array_type = _InputRecord * len(records)
    written = wintypes.DWORD()
    ok = kernel32.WriteConsoleInputW(
        handle,
        array_type(*records),
        len(records),
        ctypes.byref(written),
    )
    if should_close:
        kernel32.CloseHandle(handle)
    if not ok:
        raise OSError(ctypes.get_last_error(), "WriteConsoleInputW 失败")
    if written.value != len(records):
        raise OSError(f"WriteConsoleInputW 只写入了 {written.value}/{len(records)} 个事件")


def _write_console_text(text: str) -> None:
    records: list[_InputRecord] = []
    for ch in text:
        records.append(_make_key_record(ch, key_down=True))
        records.append(_make_key_record(ch, key_down=False))
    _write_console_records(records)


def _send_console_enter() -> None:
    _write_console_records([
        _make_key_record("\r", key_down=True, vk_code=_VK_RETURN),
        _make_key_record("\r", key_down=False, vk_code=_VK_RETURN),
    ])


def _read_console_tail(lines: int = _CONSOLE_TAIL_LINES) -> str:
    return _read_console_tail_snapshot(lines)["text"]


def _read_console_tail_snapshot(lines: int = _CONSOLE_TAIL_LINES) -> dict[str, int | str]:
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.CreateFileW(
        "CONOUT$",
        _GENERIC_READ | _GENERIC_WRITE,
        _FILE_SHARE_READ | _FILE_SHARE_WRITE,
        None,
        _OPEN_EXISTING,
        0,
        None,
    )
    if handle in (0, -1):
        raise OSError("无法获取控制台输出句柄")
    try:
        info = _ConsoleScreenBufferInfo()
        if not kernel32.GetConsoleScreenBufferInfo(handle, ctypes.byref(info)):
            raise OSError(ctypes.get_last_error(), "GetConsoleScreenBufferInfo 失败")
        width = max(1, int(info.dwSize.X))
        buffer_height = max(1, int(info.dwSize.Y))
        top = max(int(info.srWindow.Top), int(info.srWindow.Bottom) - lines + 1)
        bottom = int(info.srWindow.Bottom)
        rows = max(1, bottom - top + 1)
        length = width * rows
        buffer = ctypes.create_unicode_buffer(length)
        read = wintypes.DWORD()
        origin = _Coord(0, top)
        if not kernel32.ReadConsoleOutputCharacterW(
            handle,
            buffer,
            length,
            origin,
            ctypes.byref(read),
        ):
            raise OSError(ctypes.get_last_error(), "ReadConsoleOutputCharacterW 失败")
        data = buffer[: read.value]
        chunks = [data[i:i + width] for i in range(0, len(data), width)]
        return {
            "text": "\n".join(chunks),
            "buffer_width": width,
            "buffer_height": buffer_height,
            "window_top": int(info.srWindow.Top),
            "window_bottom": int(info.srWindow.Bottom),
            "window_left": int(info.srWindow.Left),
            "window_right": int(info.srWindow.Right),
            "cursor_x": int(info.dwCursorPosition.X),
            "cursor_y": int(info.dwCursorPosition.Y),
            "read_top": top,
            "read_bottom": bottom,
            "read_rows": rows,
            "read_chars": int(read.value),
        }
    finally:
        kernel32.CloseHandle(handle)


def _tail_debug_file(status_file: str) -> str:
    return str(Path(status_file).with_suffix(".tail.jsonl"))


def _append_tail_debug(
    debug_file: str,
    *,
    source: str,
    snapshot: dict[str, int | str],
    derived_state: str,
    command_id: str | None = None,
) -> None:
    payload = {
        "ts": time.time(),
        "source": source,
        "derived_state": derived_state,
        "command_id": command_id or "",
        **snapshot,
    }
    try:
        with open(debug_file, "a", encoding="utf-8") as f:
            f.write(json.dumps(payload, ensure_ascii=False))
            f.write("\n")
    except Exception:
        pass


def _notify_state(state: str, project_dir: str) -> None:
    notice = _build_notice(state, project_dir, warning=False)
    if not notice:
        return
    _show_notice(*notice)


def _notify_warning(state: str, project_dir: str) -> None:
    notice = _build_notice(state, project_dir, warning=True)
    if not notice:
        return
    _show_notice(*notice)


def _show_notice(title: str, message: str) -> None:
    shell = shutil.which("pwsh") or shutil.which("powershell")
    if not shell:
        return
    title_ps = title.replace("'", "''")
    message_ps = message.replace("'", "''")
    script = (
        "Add-Type -AssemblyName System.Windows.Forms; "
        "Add-Type -AssemblyName System.Drawing; "
        "Add-Type -AssemblyName System; "
        "[System.Media.SystemSounds]::Exclamation.Play(); "
        "$n=New-Object System.Windows.Forms.NotifyIcon; "
        "$n.Icon=[System.Drawing.SystemIcons]::Information; "
        f"$n.BalloonTipTitle='{title_ps}'; "
        f"$n.BalloonTipText='{message_ps}'; "
        "$n.Visible=$true; "
        f"$n.ShowBalloonTip({_NOTIFY_BALLOON_MS}); "
        f"Start-Sleep -Seconds {_NOTIFY_PROCESS_HOLD_SECONDS}; "
        "$n.Dispose()"
    )
    try:
        subprocess.Popen(
            [shell, "-NoProfile", "-WindowStyle", "Hidden", "-Command", script],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:
        pass


def _build_state_notice(state: str, project_dir: str) -> tuple[str, str] | None:
    return _build_notice(state, project_dir, warning=False)


def _build_notice(state: str, project_dir: str, *, warning: bool) -> tuple[str, str] | None:
    title = (_WARNING_TITLES if warning else _NOTIFY_TITLES).get(state)
    if not title:
        return None
    project_name = Path(project_dir).name or project_dir
    if warning:
        if state == "RunningStalled":
            return title, f"{project_name} 中的 Claude 已连续约 60 秒没有明显进展，请切回终端检查是否卡住。"
        if state == _STATE_WAITING_APPROVAL:
            return title, f"{project_name} 中的 Claude 仍在等待你批准，请切回终端选择 1/2/3 等选项继续。"
        if state == _STATE_WAITING_USER_INPUT:
            return title, f"{project_name} 中的 Claude 仍在等待你回复，请切回终端继续输入。"
    if state == _STATE_WAITING_NEXT_INSTRUCTION:
        return title, f"{project_name} 中的 Claude 已完成当前轮次，请回到主会话继续验收或追加返修。"
    if state == _STATE_WAITING_USER_INPUT:
        return title, f"{project_name} 中的 Claude 正在等待你回复，请切回终端继续对话。"
    if state == _STATE_WAITING_APPROVAL:
        return title, f"{project_name} 中的 Claude 正在等待批准，请切回终端选择 1/2/3 等选项继续。"
    if state == _STATE_WAITING_WORKSPACE_TRUST:
        return title, f"{project_name} 是首次工作区，请先在 Claude 中选择“信任此文件夹”；输入框出现后任务会自动注入一次。"
    return title, f"{project_name} 中的 Claude 状态变为 {state}，请切换到终端窗口查看。"


def _maybe_warn_long_wait(
    *,
    state: str,
    context: dict[str, float | str | None],
    project_dir: str,
    now: float,
) -> None:
    threshold = 0.0
    warning_key: str | None = None
    if state == _STATE_RUNNING:
        last_tail_change_at = float(context.get("last_tail_change_at") or 0.0)
        if not last_tail_change_at:
            return
        threshold = _RUNNING_STALL_WARNING_SECONDS
        warning_key = "RunningStalled"
        waited = now - last_tail_change_at
    elif state == _STATE_WAITING_APPROVAL:
        last_state_change_at = float(context.get("last_state_change_at") or 0.0)
        if not last_state_change_at:
            return
        threshold = _WAITING_APPROVAL_REMINDER_SECONDS
        warning_key = _STATE_WAITING_APPROVAL
        waited = now - last_state_change_at
    elif state == _STATE_WAITING_USER_INPUT:
        last_state_change_at = float(context.get("last_state_change_at") or 0.0)
        if not last_state_change_at:
            return
        threshold = _WAITING_USER_INPUT_REMINDER_SECONDS
        warning_key = _STATE_WAITING_USER_INPUT
        waited = now - last_state_change_at
    else:
        return

    if waited < threshold:
        return

    last_warning_at = float(context.get("last_warning_at") or 0.0)
    last_warning_key = str(context.get("last_warning_key") or "")
    if last_warning_at and last_warning_key == warning_key and (now - last_warning_at) < _REMINDER_THROTTLE_SECONDS:
        return

    context["last_warning_at"] = now
    context["last_warning_key"] = warning_key
    _notify_warning(warning_key, project_dir)


def _extract_waiting_user_input_summary(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    filtered = [
        line for line in lines
        if not any(marker in line for marker in _PROMPT_CURSOR_MARKERS)
        and "manual mode on" not in line.lower()
        and "? for shortcuts" not in line.lower()
        and "enter to select" not in line.lower()
    ]
    for line in reversed(filtered[-8:]):
        if "？" in line or "?" in line:
            return line
    if filtered:
        return filtered[-1]
    return "Claude 正在等待你的回复，请切回终端继续对话。"


def _update_state(
    logger: Logger,
    status_file: str,
    meta: dict[str, str | int],
    state: str,
) -> None:
    meta["phase"] = state
    meta["state"] = state
    _write_status(logger, status_file, **_merge_status(meta, heartbeat_at=time.time()))


def _mark_initial_prompt_injected(
    logger: Logger,
    status_file: str,
    meta: dict[str, str | int | float],
    context: dict[str, float | str | None],
) -> None:
    injected_at = time.time()
    context["injected_at"] = injected_at
    meta["prompt_injected_at"] = injected_at
    _update_state(logger, status_file, meta, _STATE_RUNNING)


def _write_turn_completion_sidecar(meta: dict[str, str | int]) -> dict[str, object] | None:
    path = str(meta.get("active_turn_status_file", ""))
    if not path:
        return None
    expected_run_id = str(meta.get("run_id", ""))
    expected_task_id = str(meta.get("active_task_id") or meta.get("task_id", ""))
    expected_turn_index = int(meta.get("active_turn_index", 1) or 1)
    existing = Logger().read_result(path)
    candidate = validate_turn_sidecar(
        existing,
        expected_run_id=expected_run_id,
        expected_task_id=expected_task_id,
        expected_turn_index=expected_turn_index,
        allowed_phases={SIDECAR_PHASE_CANDIDATE},
        required_waiting_for="review",
        require_summary=True,
    )
    summary = (
        str(candidate.get("summary", "")).strip()
        if candidate
        else "Claude 已完成当前轮次，正在等待主会话验收。"
    )
    artifacts = candidate.get("artifacts", []) if candidate else []
    payload = build_turn_sidecar_payload(
        run_id=expected_run_id,
        task_id=expected_task_id,
        task_path=str(meta.get("active_task_path") or meta.get("task_path", "")),
        turn_index=expected_turn_index,
        phase=SIDECAR_PHASE_COMPLETED,
        waiting_for="review",
        summary=summary,
        artifacts=artifacts,
        written_at=time.time(),
        marker="此轮任务已完成，等待验收。",
        source="visible_worker",
    )
    if candidate and str(candidate.get("task_path", "")).strip():
        payload["task_path"] = str(candidate.get("task_path", "")).strip()
    Logger().write_result(path, payload)
    return payload


def _command_watch_loop(
    logger: Logger,
    status_file: str,
    command_file: str,
    debug_file: str,
    stop_evt: threading.Event,
    meta: dict[str, str | int],
    context: dict[str, float | str | None],
) -> None:
    while not stop_evt.wait(_REUSE_COMMAND_POLL_INTERVAL):
        command = logger.read_result(command_file)
        if not command:
            continue

        command_id = str(command.get("command_id", ""))
        prompt = str(command.get("prompt", ""))
        task_id = str(command.get("task_id", ""))
        task_path = str(command.get("task_path", ""))
        turn_index = int(command.get("turn_index", int(meta.get("active_turn_index", 1) or 1)) or 1)
        completion_status_file = str(command.get("completion_status_file", ""))
        if not command_id or not prompt:
            logger.delete_result(command_file)
            continue

        try:
            snapshot = _read_console_tail_snapshot()
            tail = str(snapshot.get("text", ""))
        except Exception:
            continue

        can_inject = _can_inject_reuse_prompt(tail)
        derived_state = _STATE_WAITING_NEXT_INSTRUCTION if can_inject else _STATE_RUNNING
        _append_tail_debug(
            debug_file,
            source="command-watch",
            snapshot=snapshot,
            derived_state=derived_state,
            command_id=command_id,
        )

        if not can_inject:
            continue

        try:
            _update_state(logger, status_file, meta, _STATE_INJECTING_FOLLOWUP)
            _inject_prompt(prompt, 0.0)
            now = time.time()
            context["injected_at"] = now
            context["last_command_id"] = command_id
            context["notified_state"] = None
            context["last_state_change_at"] = now
            context["last_tail_change_at"] = now
            context["last_warning_at"] = None
            context["last_warning_key"] = None
            meta["reuse_count"] = int(meta.get("reuse_count", 0) or 0) + 1
            meta["session_stage"] = "ReuseFollowup"
            meta["active_task_id"] = task_id
            meta["active_task_path"] = task_path
            meta["active_turn_index"] = turn_index
            if completion_status_file:
                meta["active_turn_status_file"] = completion_status_file
            meta["last_command_id"] = command_id
            logger.delete_result(command_file)
            _update_state(logger, status_file, meta, _STATE_RUNNING)
        except Exception as exc:
            meta["last_command_error"] = repr(exc)
            logger.delete_result(command_file)
            _update_state(logger, status_file, meta, _STATE_RUNNING)
            print(f"[visible] 返修提示注入失败，请手动处理: {exc!r}", flush=True)


def _state_watch_loop(
    logger: Logger,
    status_file: str,
    debug_file: str,
    stop_evt: threading.Event,
    meta: dict[str, str | int],
    context: dict[str, float | str | None],
    project_dir: str,
    detect_window: float,
    watch_workspace_trust: bool = False,
) -> None:
    watch_deadline = time.time() + max(0.0, detect_window)
    while not stop_evt.wait(_STATE_POLL_INTERVAL):
        try:
            snapshot = _read_console_tail_snapshot()
            tail = str(snapshot.get("text", ""))
            now = time.time()
            detected = _classify_console_state(
                tail,
                injected_at=context.get("injected_at"),
                now=now,
                detect_workspace_trust=watch_workspace_trust,
            )
        except Exception:
            continue

        previous = context.get("detected_state")
        next_state = detected or _STATE_RUNNING
        if (
            now > watch_deadline
            and next_state in {_STATE_WAITING_LOGIN, _STATE_WAITING_STARTUP}
        ):
            next_state = _STATE_RUNNING
        tail_signature = _normalize_console_text(tail)
        if context.get("last_tail_signature") != tail_signature:
            context["last_tail_signature"] = tail_signature
            context["last_tail_change_at"] = now
        _append_tail_debug(
            debug_file,
            source="state-watch",
            snapshot=snapshot,
            derived_state=next_state,
        )
        if next_state == _STATE_WAITING_NEXT_INSTRUCTION:
            sidecar = _write_turn_completion_sidecar(meta)
            if sidecar:
                meta["latest_summary"] = str(sidecar.get("summary", "")).strip()
                meta["waiting_for"] = "review"
                artifacts = [str(item).strip() for item in sidecar.get("artifacts", []) if str(item).strip()]
                meta["latest_artifacts"] = ", ".join(artifacts)
        elif next_state == _STATE_WAITING_USER_INPUT:
            meta["latest_summary"] = _extract_waiting_user_input_summary(tail)
            meta["waiting_for"] = "user_input"
        if (
            previous
            and next_state != previous
            and previous in _NOTIFY_TITLES
            and context.get("notified_state") == previous
        ):
            context["notified_state"] = None
        if previous == next_state:
            _maybe_warn_long_wait(
                state=next_state,
                context=context,
                project_dir=project_dir,
                now=now,
            )
            continue

        context["detected_state"] = next_state
        context["last_state_change_at"] = now
        context["last_warning_at"] = None
        context["last_warning_key"] = None
        _update_state(logger, status_file, meta, next_state)

        if next_state in _NOTIFY_TITLES and context.get("notified_state") != next_state:
            context["notified_state"] = next_state
            _notify_state(next_state, project_dir)


def _inject_prompt(prompt: str, delay: float) -> None:
    time.sleep(max(0.0, delay))
    _write_console_text(prompt)
    time.sleep(_PROMPT_SUBMIT_DELAY)
    _send_console_enter()
    time.sleep(_PROMPT_RETRY_DELAY)
    try:
        tail = _read_console_tail()
    except Exception:
        return
    if _looks_like_prompt_still_waiting(tail, prompt):
        _send_console_enter()


def _initial_prompt_ready_after_delay(
    text: str,
    *,
    started_at: float,
    minimum_delay: float,
    now: float,
) -> bool:
    return bool(
        (now - started_at) >= max(0.0, minimum_delay)
        and _looks_like_initial_prompt_ready(text)
    )


def _wait_for_initial_prompt_ready(
    proc: subprocess.Popen,
    stop_evt: threading.Event,
    *,
    minimum_delay: float = 0.0,
    timeout: float | None = None,
) -> bool:
    """等待最短稳定时间结束且 Claude 正常输入框可用。"""
    started_at = time.monotonic()
    deadline = started_at + max(0.0, timeout) if timeout is not None else None
    while proc.poll() is None and not stop_evt.is_set():
        now = time.monotonic()
        if deadline is not None and now >= deadline:
            return False
        try:
            snapshot = _read_console_tail_snapshot()
            if _initial_prompt_ready_after_delay(
                str(snapshot.get("text", "")),
                started_at=started_at,
                minimum_delay=minimum_delay,
                now=now,
            ):
                return True
        except Exception:
            # Console 临时不可读时继续轮询，不能把异常误判为就绪。
            pass
        stop_evt.wait(_STATE_POLL_INTERVAL)
    return False


def run(args: argparse.Namespace) -> int:
    logger = Logger()
    task = TaskManager().load_task(args.task_file)
    project_dir = str(Path(args.project).resolve())
    stop_evt = threading.Event()
    started_at = time.time()
    context: dict[str, float | str | None] = {
        "injected_at": None,
        "detected_state": None,
        "notified_state": None,
        "last_command_id": None,
        "last_state_change_at": started_at,
        "last_tail_signature": None,
        "last_tail_change_at": started_at,
        "last_warning_at": None,
        "last_warning_key": None,
    }
    debug_file = _tail_debug_file(args.status_file)
    initial_prompt = task.build_prompt(
        args.completion_status_file,
        run_id=args.run_id,
        turn_index=args.turn_index,
    )
    meta: dict[str, str | int] = {
        "pid": os.getpid(),
        "project_dir": project_dir,
        "session_id": args.session_id,
        "run_id": args.run_id,
        "run_dir": args.run_dir,
        "task_id": task.task_id,
        "task_path": str(task.task_path),
        "active_task_id": task.task_id,
        "active_task_path": str(task.task_path),
        "active_turn_index": args.turn_index,
        "active_turn_status_file": args.completion_status_file,
        "tail_debug_file": debug_file,
        "session_stage": "InitialAutoRun",
        "reuse_count": 0,
        "latest_summary": "",
        "latest_artifacts": "",
        "waiting_for": "",
        "prompt_injected_at": 0.0,
        "phase": "Starting",
        "state": "Starting",
    }

    _write_status(
        logger,
        args.status_file,
        **_merge_status(meta, started_at=started_at, heartbeat_at=started_at),
    )
    threading.Thread(
        target=_heartbeat_loop,
        args=(logger, args.status_file, stop_evt, meta),
        name="visible-heartbeat",
        daemon=True,
    ).start()

    print("=" * 60, flush=True)
    print("[visible] Agent Runtime —— Visible Claude Worker", flush=True)
    print(f"[visible] project : {project_dir}", flush=True)
    print(f"[visible] session : {args.session_id}", flush=True)
    print(f"[visible] task    : {task.task_path}", flush=True)
    print(f"[visible] claude  : {args.claude}", flush=True)
    print("=" * 60, flush=True)
    print(
        f"[visible] Phase 2: 至少等待 {args.startup_delay:g}s，且检测到正常输入框后才自动注入；"
        f"{args.detect_window:g}s 内未就绪则提示手动信任。",
        flush=True,
    )
    print("", flush=True)

    try:
        cmd = _parse_command(args.claude)
        meta["phase"] = "LaunchingClaude"
        meta["state"] = "LaunchingClaude"
        _write_status(logger, args.status_file, **_merge_status(meta, heartbeat_at=time.time()))

        proc = subprocess.Popen(cmd, cwd=project_dir)
        meta["claude_pid"] = proc.pid
        _update_state(logger, args.status_file, meta, _STATE_RUNNING)
        threading.Thread(
            target=_state_watch_loop,
            args=(
                logger, args.status_file, debug_file, stop_evt, meta, context, project_dir,
                args.detect_window, args.wait_for_workspace_trust,
            ),
            name="visible-state-watch",
            daemon=True,
        ).start()
        threading.Thread(
            target=_command_watch_loop,
            args=(logger, args.status_file, args.command_file, debug_file, stop_evt, meta, context),
            name="visible-command-watch",
            daemon=True,
        ).start()

        try:
            print("[visible] 等待 Claude 输入框稳定并满足最短启动延迟…", flush=True)
            if not _wait_for_initial_prompt_ready(
                proc,
                stop_evt,
                minimum_delay=args.startup_delay,
                timeout=args.detect_window,
            ):
                print(
                    "[visible] 启动窗口内未确认可注入输入框。项目可能未信任；"
                    "请关闭窗口，手动运行 claude 完成信任后重试。",
                    flush=True,
                )
            else:
                _update_state(logger, args.status_file, meta, "InjectingPrompt")
                _inject_prompt(initial_prompt, 0.0)
                _mark_initial_prompt_injected(logger, args.status_file, meta, context)
        except Exception as inject_exc:
            _update_state(logger, args.status_file, meta, _STATE_RUNNING)
            print(f"[visible] 自动注入失败，请手动粘贴任务提示：{inject_exc!r}", flush=True)
            print(f"[visible] 手动提示：{initial_prompt}", flush=True)

        exit_code = proc.wait()
        duration = time.time() - started_at
        summary = "visible mode Phase 2 会话已退出，当前仍未接入自动摘要。"
        state = "Exit" if exit_code == 0 else "Aborted"

        logger.write_history(
            task.task_id,
            project_dir=project_dir,
            exit_code=exit_code,
            duration=duration,
            summary=summary,
            state=state,
        )
        _write_result(
            logger,
            args.result_file,
            exit_code=exit_code,
            task_id=task.task_id,
            task_path=str(task.task_path),
            duration=duration,
            state=state,
            summary=summary,
        )
        _write_status(
            logger,
            args.status_file,
            **_merge_status(
                meta,
                phase="Finished",
                state=state,
                exit_code=exit_code,
                duration=duration,
                summary=summary,
                heartbeat_at=time.time(),
                finished_at=time.time(),
            ),
        )
        return exit_code
    except Exception as exc:
        duration = time.time() - started_at
        summary = f"visible mode 启动失败: {exc!r}"
        _write_result(
            logger,
            args.result_file,
            exit_code=1,
            task_id=task.task_id,
            task_path=str(task.task_path),
            duration=duration,
            state="Failed",
            summary=summary,
        )
        _write_status(
            logger,
            args.status_file,
            **_merge_status(
                meta,
                phase="Failed",
                state="Failed",
                exit_code=1,
                duration=duration,
                summary=summary,
                heartbeat_at=time.time(),
                finished_at=time.time(),
            ),
        )
        print(f"[visible] 启动失败: {exc!r}", flush=True)
        return 1
    finally:
        stop_evt.set()


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
