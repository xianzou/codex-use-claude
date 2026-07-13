"""claude_worker.py

Claude Code Worker（hidden mode）。核心实现：通过 ConPTY (pywinpty) 启动一个真实的
PowerShell 7 + Claude Code 终端，并把 PTY 的输出实时转发到当前终端，
让用户看到完整的执行过程；同时把当前终端的输入转发回 PTY，实现随时接管。

关键点（对应 task.md 要求）：
  - 保留真实 Terminal：使用 ConPTY，不是后台 subprocess
  - 用户能看到完整过程：PTY 输出转发到 stdout
  - 不使用键盘模拟：直接写 PTY 输入流 (pty.write)，不调用 SendInput/keybd_event
  - 随时人工接管：stdin 转发线程

配置统一来自 config.Config；日志/历史统一走 logger.Logger。
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from config import Config
from logger import Logger

try:
    from winpty import PTY  # pywinpty 提供的 ConPTY 后端
except ImportError as e:  # pragma: no cover
    raise ImportError(
        "未找到 pywinpty。请先安装：\n"
        "    pip install pywinpty\n"
        "(pywinpty 提供 ConPTY 支持，是本项目的核心依赖)"
    ) from e


# ---------------------------------------------------------------------- #
# 生命周期
# ---------------------------------------------------------------------- #
class WorkerState(str, Enum):
    IDLE = "Idle"
    STARTING = "Starting"
    WAITING_PWSH = "WaitingPwsh"
    WAITING_CLAUDE = "WaitingClaude"
    INJECT_PROMPT = "InjectPrompt"
    RUNNING = "Running"
    COMPLETED = "Completed"
    EXIT = "Exit"


# 终端控制序列：CSI（含私有模式 <>=?）、OSC（窗口标题等，以 BEL 或 ST 结尾）、
# 字符集指派、单字符转义、残留 BEL。Summary 提取与提示符匹配前都要清掉。
_ANSI_RE = re.compile(
    r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"   # OSC（如 ]0;title BEL）
    r"|\x1b\[[0-9;?<>=]*[a-zA-Z]"          # CSI（含 [?25l [>4m [<u 等）
    r"|\x1b[\(\)][AB012]"                  # 字符集指派 ( B ) 0
    r"|\x1b[=>]"                           # 字符集
    r"|\x1b[NNOc]"                         # SS2/SS3/重置等
    r"|\x07"                               # 残留 BEL
)
# 装饰字符：spinner 动画、box-drawing、圆点、箭头、间隔点等。清掉后只剩正文。
_DECORATION_RE = re.compile(
    r"[✻✶✢✽✠✲✱⠂⠐⠙⠹⠸⠼⠴⠦⠧⠇⠏●◦•▪▫◐◑✳✴↻↺─━│┃╭╮╰╯▛▜▝▘▌▐▀▄█▙▟▚▞↑↓←→⎿·]+"
)
# 可读正文片段：中文/字母/数字/常用中英文标点/空格
_READABLE_RE = re.compile(
    r"[一-鿿A-Za-z0-9_,\.;:!?，。、；：！？（）()\-\s\"'/]+"
)
# spinner / 状态噪声（重复出现，干扰摘要提取）
_NOISE_RE = re.compile(
    r"thinking with high effort"
    r"|\b\d+\s*tokens?\b"
    r"|\b(?:thought|thinking) for \d+s?\b"
)


def strip_ansi(text: str) -> str:
    """去掉 ANSI/OSC 等终端控制序列。"""
    return _ANSI_RE.sub("", text)


@dataclass
class WorkerResult:
    state: WorkerState
    exit_code: int
    duration: float
    summary: str = ""
    tail: str = ""


class ClaudeWorker:
    """hidden mode 下的 Claude Code Worker。"""

    # Claude Code 启动后通常会出现这些标志
    CLAUDE_READY_PATTERNS = (
        r"Welcome to Claude Code",
        r"Welcome back",
        r"Try \"quick\"",
        r"/help",
        r"cwd:",
    )
    # PowerShell 提示符
    PWSH_PROMPT_PATTERNS = (r"PS\s+.*>\s*$", r"PS\s+.*>\s")
    # Claude approval UI 关键文本。命中后应提醒用户切回可见窗口处理。
    APPROVAL_MARKS = (
        "This command requires approval",
        "Do you want to proceed?",
        "manual approval required",
        "1. Yes",
    )
    BUFFER_MAX = 262144
    FRESH_BUFFER_MAX = 16384

    def __init__(self, config: Config, logger: Logger):
        self.config = config
        self.logger = logger

        self.project_dir = config.resolved_project()
        self.pwsh_path = config.pwsh_path
        self.claude_cmd = config.claude_cmd
        self.cols = config.cols
        self.rows = config.rows
        self.ready_timeout = config.ready_timeout
        self.pwsh_ready_timeout = config.pwsh_ready_timeout
        self.completion_idle = config.completion_idle
        self.final_exit_timeout = config.final_exit_timeout
        self.auto_exit = config.auto_exit

        # 运行日志（PTY 原始输出），由 Logger 统一管理
        self.log_path, self._log_file = logger.open_run_log()

        self.pty: PTY | None = None
        self.state = WorkerState.IDLE
        self.exit_code: int | None = None

        # 解码后的输出缓冲（仅保留尾部，用于匹配与摘要）
        self._buffer = ""
        self._buffer_lock = threading.Lock()
        self._last_output_at = time.monotonic()
        # Claude 状态标记时间戳：只在 _on_output（有新输出）时更新，
        # 避免空闲时反复重扫缓冲把陈旧标记当成当前状态。
        self._ever_working = False
        self._last_work_at = 0.0
        self._last_idle_mark_at = 0.0
        # 在“判定完成”那一刻捕获的摘要（此时 shutdown 还没污染缓冲），
        # 避免退出序列（pwsh 提示符/exit 回显/窗口标题）挤进摘要。
        self._completion_summary = ""
        # “新鲜缓冲”：发送 /exit 前开启，只采集之后的输出。用于可靠检测 Claude
        # 退出后“新鲜的”pwsh 提示符，避免匹配到 Claude 启动前的陈旧 pwsh 提示符。
        self._fresh_buffer = ""
        self._capturing_fresh = False
        # Claude 是否已通过 /exit 干净退出（用于覆盖后续强杀 pwsh 的退出码）
        self._claude_clean_exit = False
        # approval UI 检测：进入时发一次系统通知，避免重复轰炸
        self._approval_active = False
        self._approval_wait_logged = False
        self._last_approval_notify_at = 0.0
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []

    # ================================================================== #
    # 内部：状态与输出
    # ================================================================== #
    def _set_state(self, state: WorkerState) -> None:
        self.state = state
        self._runtime_emit(f"[runtime] state -> {state.value}")

    def _on_output(self, data) -> None:
        """PTY 读取线程每拿到一段输出就调用。

        pywinpty 的 read 返回 str（早期文档写 bytes，实际为 str）。
        这里做一次归一化，保证后续按 str 处理。
        """
        if not data:
            return
        if isinstance(data, bytes):
            data = data.decode("utf-8", errors="replace")
        text: str = data
        # 写运行日志文件（统一转 utf-8）
        try:
            self._log_file.write(text.encode("utf-8"))
            self._log_file.flush()
        except Exception:
            pass
        # 原样转发到当前终端，让 Claude 自己的 TUI 完整重绘。
        try:
            sys.stdout.write(text)
            sys.stdout.flush()
        except Exception:
            pass
        with self._buffer_lock:
            # 保留较大窗口，避免 spinner 输出把 Claude 的最终总结挤出缓冲
            self._buffer = (self._buffer + text)[-self.BUFFER_MAX:]
            if self._capturing_fresh:
                self._fresh_buffer = (self._fresh_buffer + text)[-self.FRESH_BUFFER_MAX:]
        self._last_output_at = time.monotonic()
        self._track_marks()
        self._track_approval()

    def _runtime_emit(self, msg: str) -> None:
        """runtime 日志只在当前终端直跑时显示，避免污染 Claude TUI 界面。"""
        self.logger.emit(msg, console=self.config.no_new_tab)

    def _track_marks(self) -> None:
        """根据【新输出】更新 Claude 工作态/空闲态标记时间戳。

        用 rfind 在缓冲尾部找最后出现的位置，按缓冲顺序（=输出顺序）判断
        当前是工作态还是空闲态。只在有新输出时调用，空闲时时间戳保持不变。
        """
        with self._buffer_lock:
            tail = self._buffer[-512:]
        last_work = tail.rfind(self.WORK_MARK)
        last_idle = max(tail.rfind(m) for m in self.IDLE_MARKS)
        if last_work == -1 and last_idle == -1:
            return
        now = time.monotonic()
        if last_idle > last_work:
            self._last_idle_mark_at = now
        else:
            if not self._ever_working:
                self._runtime_emit("[runtime] 观察到 Claude 进入工作态")
            self._ever_working = True
            self._last_work_at = now

    def _tail_plain(self, n: int = 1200) -> str:
        with self._buffer_lock:
            return strip_ansi(self._buffer)[-n:]

    def _track_approval(self) -> None:
        """检测 Claude 是否进入 approval UI，并在首次进入时发系统通知。"""
        tail = self._tail_plain(4000)
        approval_now = any(mark in tail for mark in self.APPROVAL_MARKS)
        if approval_now and not self._approval_active:
            self._approval_active = True
            self._approval_wait_logged = False
            self._runtime_emit("[runtime] 检测到 Claude 正在等待授权确认")
            now = time.monotonic()
            if now - self._last_approval_notify_at > 10:
                self._last_approval_notify_at = now
                self._notify_approval()
        elif not approval_now and self._approval_active:
            self._approval_active = False
            self._approval_wait_logged = False
            self._runtime_emit("[runtime] Claude 已离开授权确认界面")

    def _notify_approval(self) -> None:
        """发一次系统级提示，提醒用户切回 Claude 窗口处理 approval。"""
        title = "Claude Worker 等待授权"
        project_name = Path(self.project_dir).name or self.project_dir
        message = f"{project_name} 中的 Claude 任务正在等待批准，请切换到终端窗口处理。"
        title_ps = title.replace("'", "''")
        message_ps = message.replace("'", "''")
        script = (
            "Add-Type -AssemblyName System.Windows.Forms; "
            "Add-Type -AssemblyName System.Drawing; "
            "$n=New-Object System.Windows.Forms.NotifyIcon; "
            "$n.Icon=[System.Drawing.SystemIcons]::Information; "
            f"$n.BalloonTipTitle='{title_ps}'; "
            f"$n.BalloonTipText='{message_ps}'; "
            "$n.Visible=$true; "
            "$n.ShowBalloonTip(5000); "
            "Start-Sleep -Seconds 6; "
            "$n.Dispose()"
        )
        try:
            subprocess.Popen(
                [self.pwsh_path, "-NoProfile", "-WindowStyle", "Hidden", "-Command", script],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception as e:
            self._runtime_emit(f"[runtime] 发送系统通知失败: {e!r}")

    # turn 汇总行标志：Claude 一轮结束会输出 "<动词> for <N>s"（动词不固定且可能含
    # 重音/Unicode 字符，如 Sautéed/Cogitated/Crunched/Whatchamacalliting 等），
    # 其前是最终正文，其后是空闲提示符。用 \w+（Unicode）匹配动词。
    _TURN_SUMMARY_RE = re.compile(r"\b\w+ for \d+s?\b")

    def _extract_summary(self) -> str:
        """从 PTY 输出缓冲里提取 Claude 最后一条自然语言总结。

        不再直接截尾巴（会混入 spinner、控制序列、exit、pwsh 提示符）。
        流程：strip_ansi（含 OSC/BEL）→ 去装饰字符 → 去 spinner 噪声 → 折叠空白 →
        截掉空闲提示符 / pwsh 提示符 / exit 回显 / turn 汇总行之后的内容 →
        在剩余正文里取最长且含中文的可读片段（摘要通常是正文里最长的一段）。
        """
        with self._buffer_lock:
            raw = self._buffer
        text = strip_ansi(raw)
        text = _DECORATION_RE.sub(" ", text)
        text = _NOISE_RE.sub(" ", text)
        text = re.sub(r"\s+", " ", text).strip()
        # 截掉“空闲提示符及之后”（含退出阶段）。只用 ❯：它定位 Claude 回到输入态的
        # 最后一个提示符。不要再用 "? for shortcuts" / "(base) PS" 等——它们会匹配到
        # 欢迎屏或启动前的初始 pwsh 提示符，rfind 会把整段工作输出切掉。
        i = text.rfind("❯")
        if i != -1:
            text = text[:i]
        # 截掉最后一个 turn 汇总行（"<动词> for <N>s"）及之后
        matches = list(self._TURN_SUMMARY_RE.finditer(text))
        if matches:
            text = text[:matches[-1].start()]
        # 取含中文的可读片段，排除注入的提示语回显（“请阅读…后开始工作”）。
        # 选【最后一个】——最终正文在 turn 汇总行之前、是时间上最后的中文片段，
        # 比“最长”更可靠（注入回显含长路径，可能比正文还长）。
        cjk = [r.strip() for r in _READABLE_RE.findall(text)
               if len(r.strip()) >= 6
               and re.search(r"[一-鿿]", r)
               and "请阅读" not in r and "后开始工作" not in r]
        pool = cjk if cjk else [r.strip() for r in _READABLE_RE.findall(text) if len(r.strip()) >= 6]
        if not pool:
            return ""
        best = pool[-1]
        # 去掉开头的 spinner 残片（首个中文之前的数字/标点/小写片段，最多 20 字符）
        best = re.sub(r"^[^一-鿿]{1,20}(?=[一-鿿])", "", best).strip()
        return best

    # ================================================================== #
    # 内部：PTY 写入
    # ================================================================== #
    def _write(self, text: str) -> None:
        assert self.pty is not None, "PTY 尚未启动"
        # 终端里回车用 \r；pywinpty 的 write 接收 str
        data = text.replace("\n", "\r")
        self.pty.write(data)
        self._last_output_at = time.monotonic()

    def _send_key(self, key: str) -> None:
        assert self.pty is not None
        self.pty.write(key)
        self._last_output_at = time.monotonic()

    # ================================================================== #
    # 内部：等待匹配
    # ================================================================== #
    def _wait_for(self, patterns, timeout: float, label: str) -> bool:
        compiled = [re.compile(p) for p in patterns]
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._stop.is_set():
                return False
            tail = self._tail_plain(4000)
            for rx in compiled:
                if rx.search(tail):
                    self._runtime_emit(f"[runtime] matched {label}: {rx.pattern}")
                    return True
            time.sleep(0.1)
        return False

    def _start_fresh(self) -> None:
        """开启“新鲜缓冲”：清空并只采集之后的输出。用于在 /exit 后只看新输出，
        避免匹配到 Claude 启动前遗留的陈旧 pwsh 提示符。"""
        with self._buffer_lock:
            self._fresh_buffer = ""
            self._capturing_fresh = True

    def _wait_for_fresh(self, patterns, timeout: float, label: str) -> bool:
        """在“新鲜缓冲”里匹配，确保只看 /exit 之后的输出。"""
        compiled = [re.compile(p) for p in patterns]
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._stop.is_set():
                return False
            with self._buffer_lock:
                tail = strip_ansi(self._fresh_buffer)
            for rx in compiled:
                if rx.search(tail):
                    self._runtime_emit(f"[runtime] matched {label}: {rx.pattern}")
                    return True
            time.sleep(0.1)
        return False

    # ================================================================== #
    # 生命周期：启动
    # ================================================================== #
    def start(self) -> None:
        """启动 PowerShell 7（在 project_dir 中），并开启转发线程。"""
        self._set_state(WorkerState.STARTING)

        # 禁用 Claude Code 自动更新：避免任务进行中触发更新导致注入丢失/会话中断。
        # 仅作用于本 Worker 进程（PTY 子进程继承），不修改 Claude Code 本体。
        os.environ.setdefault("DISABLE_AUTOUPDATER", "1")

        pwsh_full = shutil.which(self.pwsh_path) or self.pwsh_path
        self._runtime_emit(f"[runtime] pwsh = {pwsh_full}")
        self._runtime_emit(f"[runtime] project = {self.project_dir}")
        self._runtime_emit(f"[runtime] log = {self.log_path}")

        # pywinpty 的 PTY 需要在构造时给定列/行
        self.pty = PTY(self.cols, self.rows)
        try:
            self.pty.set_size(self.cols, self.rows)
        except Exception:
            pass
        ok = self.pty.spawn(
            appname=pwsh_full,
            cmdline="-NoLogo",
            cwd=self.project_dir,
            env=None,  # 继承当前环境变量（含 PATH，使 claude 可被找到）
        )
        if not ok:
            raise RuntimeError(f"PTY.spawn 失败：{pwsh_full}")

        # 输出转发线程：PTY -> stdout
        t_out = threading.Thread(target=self._reader_loop, name="pty-reader", daemon=True)
        # 输入转发线程：stdin -> PTY（实现随时人工接管）
        t_in = threading.Thread(target=self._stdin_loop, name="pty-stdin", daemon=True)
        t_out.start()
        t_in.start()
        self._threads.extend([t_out, t_in])

    def _reader_loop(self) -> None:
        while not self._stop.is_set():
            try:
                data = self.pty.read(4096, blocking=False)  # type: ignore[union-attr]
            except Exception:
                # PTY 关闭
                break
            if data:
                self._on_output(data)
            else:
                if not self.pty.isalive():  # type: ignore[union-attr]
                    break
                time.sleep(0.02)
        # 进程退出
        try:
            self.exit_code = self.pty.get_exitstatus()  # type: ignore[union-attr]
        except Exception:
            self.exit_code = 0
        self._runtime_emit(f"[runtime] PTY 进程结束，exit_code={self.exit_code}")
        self._stop.set()

    def _stdin_loop(self) -> None:
        """把用户在当前终端的输入转发到 PTY，实现随时接管。"""
        try:
            for line in iter(sys.stdin.readline, ""):
                if self._stop.is_set():
                    break
                # 终端回车用 \r
                self._write(line.rstrip("\r\n") + "\r")
        except Exception:
            pass

    # ================================================================== #
    # 生命周期：Claude
    # ================================================================== #
    def launch_claude(self) -> None:
        """等 PowerShell 就绪后，在其中启动 Claude Code。"""
        self._set_state(WorkerState.WAITING_PWSH)
        if not self._wait_for(self.PWSH_PROMPT_PATTERNS, self.pwsh_ready_timeout, "pwsh-prompt"):
            # 退而求其次：等待一小段时间后直接发命令
            self._runtime_emit("[runtime] 未检测到 PowerShell 提示符，继续尝试启动 Claude")
        self._set_state(WorkerState.WAITING_CLAUDE)
        self._write(f"{self.claude_cmd}\r")
        if not self._wait_for(self.CLAUDE_READY_PATTERNS, self.ready_timeout, "claude-ready"):
            raise TimeoutError(
                f"等待 Claude Code 就绪超时（{self.ready_timeout}s）。"
                "请检查 claude 是否已登录、是否在 PATH 中。"
            )
        # 让欢迎屏完整渲染、输入框就绪后再注入，降低首次提交丢失概率
        time.sleep(1.0)

    def inject_prompt(self, prompt: str) -> None:
        """向 Claude 注入任务提示并回车。

        把“文本”和“回车”分两次写、中间留一点时间，让 Claude 输入框先把
        文本处理完再提交。一次性写 "文本\\r" 时，\\r 偶尔会在输入框就绪前到达
        导致提交丢失（实测会出现 prompt 停在输入框里不提交的情况）。
        """
        self._set_state(WorkerState.INJECT_PROMPT)
        self._runtime_emit(f"[runtime] 注入提示: {prompt}")
        self._write(prompt)
        time.sleep(0.6)
        self._send_key("\r")
        # 兜底：若一段时间后仍未进入工作态且提示仍停在输入框，重发一次回车
        time.sleep(2.5)
        if not self._ever_working and not self._stop.is_set():
            tail = self._tail_plain(300)
            if prompt[:16] in tail and self.WORK_MARK not in tail:
                self._runtime_emit("[runtime] 提示似乎未提交，重发回车")
                self._send_key("\r")
        self._set_state(WorkerState.RUNNING)

    # Claude Code 状态行标志（底部）：
    #   工作中：含 "esc to interrupt"
    #   空闲等待输入：含 "? for shortcuts" 或 'Try "'
    WORK_MARK = "esc to interrupt"
    IDLE_MARKS = ("? for shortcuts", 'Try "')

    def wait_for_completion(self) -> bool:
        """等待 Claude 完成任务。返回 True=完成；False=从未进入工作态等失败。

        判据：
          - 正常完成：曾进入工作态 + 回到空闲输入态 + 静默 confirm 秒；
          - 静默兜底：曾进入工作态 + 超长静默（completion_idle*5）。
            仅“确实开始工作过”才允许走兜底，避免把“没真开始干活”判成完成；
          - 从未工作：注入后 no_work_timeout 内仍未进入工作态 → 判失败（返回 False）。
        标记时间戳只在有新输出时更新（见 _track_marks），慢模型“思考间隙”的静默
        不会把陈旧工作标记刷新成当前态，避免误判。
        """
        confirm = max(3.0, min(self.completion_idle, 8.0))
        start = time.monotonic()
        deadline = start + 6 * 3600  # 上限 6 小时
        no_work_timeout = max(self.ready_timeout, 90.0)  # 注入后多久还没干活就判失败
        while time.monotonic() < deadline and not self._stop.is_set():
            time.sleep(0.5)
            now = time.monotonic()
            idle = now - self._last_output_at
            if self._approval_active:
                if not self._approval_wait_logged:
                    self._runtime_emit("[runtime] Claude 当前停在授权确认界面，暂停自动完成判定")
                    self._approval_wait_logged = True
                continue
            # 从未进入工作态：超过 no_work_timeout 仍未干活 → 失败
            if not self._ever_working and (now - start) > no_work_timeout:
                self._runtime_emit(
                    f"[runtime] 注入后 {no_work_timeout:.0f}s 内 Claude 未开始工作，判定失败"
                )
                self._set_state(WorkerState.COMPLETED)
                return False
            # 正常完成：曾工作 + 回到空闲态 + 静默
            if (
                self._ever_working
                and self._last_idle_mark_at > self._last_work_at
                and idle > confirm
            ):
                self._runtime_emit("[runtime] Claude 回到空闲输入态且静默，判定任务完成")
                self._completion_summary = self._extract_summary()
                self._set_state(WorkerState.COMPLETED)
                return True
            # 静默兜底：仅当确实工作过
            if self._ever_working and (now - start) > 30 and idle > self.completion_idle * 5:
                self._runtime_emit(f"[runtime] 输出静默 {idle:.0f}s（兜底），判定任务完成")
                self._completion_summary = self._extract_summary()
                self._set_state(WorkerState.COMPLETED)
                return True
        self._set_state(WorkerState.COMPLETED)
        # 到 6h 上限：曾工作算完成，否则失败
        if self._ever_working:
            self._completion_summary = self._extract_summary()
            return True
        return False

    def shutdown(self) -> None:
        """退出 Claude 并关闭 PTY。

        步骤：
          1. 清空输入框（Claude 会把上一条 prompt 保留为草稿），发 /exit 退出 Claude；
          2. 等 Claude 退出、回到 PowerShell 提示符后，发 exit 关闭 pwsh，
             使 PTY 干净退出（exit code 0）；
          3. 超时则 Ctrl-C，最后兜底强杀。
        """
        if self._stop.is_set():
            return
        self._runtime_emit("[runtime] 清空输入框并发送 /exit 退出 Claude")
        self._send_key("\x1b")   # Escape：退出补全/菜单
        time.sleep(0.15)
        self._send_key("\x15")   # Ctrl-U：清空当前输入行
        time.sleep(0.15)
        self._write("/exit\r")

        # 用“新鲜缓冲”检测 Claude 退出后的 pwsh 提示符，避免匹配到启动前的陈旧提示符
        self._start_fresh()
        if self._wait_for_fresh(self.PWSH_PROMPT_PATTERNS, 15.0, "pwsh-prompt-after-claude-exit"):
            self._claude_clean_exit = True
            self._runtime_emit("[runtime] Claude 已干净退出，回到 PowerShell；发送 exit 关闭 shell")
            time.sleep(0.5)  # 让 pwsh 提示符稳定后再发 exit，减少丢失
            # 尝试三次 exit：首次可能在 pwsh 刷新提示符时被丢弃
            for _ in range(3):
                self._write("exit\r")
                if self._wait_exit(4.0):
                    return
                time.sleep(0.5)
            self._runtime_emit("[runtime] PowerShell 未自行退出，强制终止")
            self._force_kill()
            self._wait_exit(3.0)
        else:
            # Claude 没退：Ctrl-C 再尝试回到 pwsh，然后 exit
            self._runtime_emit("[runtime] /exit 未生效，发送 Ctrl-C")
            self._send_key("\x03")
            time.sleep(0.3)
            self._send_key("\x03")
            self._start_fresh()
            if self._wait_for_fresh(self.PWSH_PROMPT_PATTERNS, 5.0, "pwsh-prompt-after-ctrlc"):
                self._write("exit\r")
                self._wait_exit(5.0)
            if not self._stop.is_set():
                self._runtime_emit("[runtime] 仍未退出，强制终止")
                self._force_kill()
                self._wait_exit(3.0)

    def _force_kill(self) -> None:
        """强制终止 PTY 子进程（最后的保底）。依次尝试多种方式，避免单一方式失败导致挂起。"""
        pid = getattr(self.pty, "pid", None)
        if not pid:
            return
        self._runtime_emit(f"[runtime] 强制终止 PTY 进程 pid={pid}")
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        # 方式 1：taskkill /F /T（连同子进程）
        for args in (["taskkill", "/F", "/T", "/PID", str(pid)],
                     ["taskkill", "/F", "/PID", str(pid)]):
            try:
                r = subprocess.run(args, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, creationflags=flags)
                if r.returncode == 0 and not self.pty.isalive():
                    return
            except Exception as e:
                self._runtime_emit(f"[runtime] {args[0]} 尝试失败: {e!r}")
        # 方式 2：os.kill（Windows 上等价 TerminateProcess）
        try:
            import signal
            os.kill(pid, signal.SIGTERM)
            if not self.pty.isalive():
                return
        except Exception as e:
            self._runtime_emit(f"[runtime] os.kill 失败: {e!r}")
        # 方式 3：ctypes TerminateProcess
        try:
            import ctypes
            PROCESS_TERMINATE = 0x0001
            h = ctypes.windll.kernel32.OpenProcess(PROCESS_TERMINATE, False, pid)
            if h:
                ctypes.windll.kernel32.TerminateProcess(h, 1)
                ctypes.windll.kernel32.CloseHandle(h)
        except Exception as e:
            self._runtime_emit(f"[runtime] TerminateProcess 失败: {e!r}")
        if self.pty.isalive():
            self._runtime_emit("[runtime] 所有强制终止方式均未生效，PTY 进程可能残留")

    def _wait_exit(self, timeout: float | None = None) -> bool:
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            if self._stop.is_set():
                return True
            if deadline and time.monotonic() > deadline:
                return False
            time.sleep(0.1)

    def wait_for_exit(self, timeout: float | None = None) -> int:
        """阻塞直到 PTY 进程退出，返回退出码。"""
        self._wait_exit(timeout)
        self._set_state(WorkerState.EXIT)
        try:
            self._log_file.close()
        except Exception:
            pass
        return self.exit_code if self.exit_code is not None else 0

    # ================================================================== #
    # 高层：一次性运行
    # ================================================================== #
    def run(self, prompt: str) -> WorkerResult:
        """完整跑一遍：启动 -> Claude -> 注入 -> 等完成 -> 退出。"""
        t0 = time.monotonic()
        self.start()
        self.launch_claude()
        self.inject_prompt(prompt)
        completed = False
        if self.auto_exit:
            completed = self.wait_for_completion()
            self.shutdown()
            # 等待 PTY 结束；超时则强制终止，保证 Worker 不会无限挂起
            if not self._wait_exit(self.final_exit_timeout):
                self._runtime_emit("[runtime] Claude 未在超时内退出，强制终止")
                self._force_kill()
                self._wait_exit(5.0)
        code = self.wait_for_exit(timeout=15.0)
        # 若 PTY 仍存活（force-kill 也未生效），不再无限等待——退出码由下面的
        # clean_exit + completed 逻辑决定，daemon 读线程会随主进程结束而终止。
        # 退出码：
        #   Claude 干净退出 + 任务确实完成 → 0；
        #   Claude 干净退出 但任务未完成（注入失败 / 卡欢迎页 / 长时间无响应）→ 1；
        #   非干净退出（强杀）→ 保留 PTY 退出码（通常非 0）。
        if self._claude_clean_exit:
            code = 0 if completed else 1
        # Summary：优先用“判定完成”那一刻捕获的（shutdown 退出序列还没污染缓冲），
        # 兜底再从当前缓冲提取一次。已 strip_ansi（含 OSC/BEL）+ 去装饰 + 截退出残骸。
        summary = self._completion_summary or self._extract_summary()
        if not completed:
            note = "[runtime] 任务未正常完成（Claude 未进入工作态或未返回结果）"
            summary = f"{summary} {note}" if summary else note
        return WorkerResult(
            state=self.state,
            exit_code=code,
            duration=time.monotonic() - t0,
            summary=summary,
            tail=self._tail_plain(400),
        )


__all__ = ["ClaudeWorker", "WorkerState", "WorkerResult"]
