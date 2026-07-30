import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import delegate
import visible_worker
from task_manager import TaskInfo


class VisibleSessionReuseTests(unittest.TestCase):
    def test_waiting_review_notification_message_is_explicit(self) -> None:
        title, message = visible_worker._build_state_notice(
            visible_worker._STATE_WAITING_NEXT_INSTRUCTION,
            "E:/demo/project",
        )

        self.assertEqual(title, "Claude 已完成，等待验收")
        self.assertIn("已完成当前轮次", message)
        self.assertIn("继续验收或追加返修", message)

    def test_waiting_user_input_notice_is_explicit(self) -> None:
        title, message = visible_worker._build_state_notice(
            visible_worker._STATE_WAITING_USER_INPUT,
            "E:/demo/project",
        )

        self.assertEqual(title, "Claude 等待回复")
        self.assertIn("正在等待你回复", message)

    def test_waiting_approval_notice_is_explicit(self) -> None:
        title, message = visible_worker._build_state_notice(
            visible_worker._STATE_WAITING_APPROVAL,
            "E:/demo/project",
        )

        self.assertEqual(title, "Claude 等待批准")
        self.assertIn("等待批准", message)

    def test_notify_state_for_approval_plays_sound_and_balloon(self) -> None:
        with patch("visible_worker.shutil.which", return_value="C:/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"), \
             patch("visible_worker.subprocess.Popen") as mocked_popen:
            visible_worker._notify_state(visible_worker._STATE_WAITING_APPROVAL, "E:/demo/project")

        mocked_popen.assert_called_once()
        command = mocked_popen.call_args.args[0]
        self.assertIn("SystemSounds", command[-1])
        self.assertIn("BalloonTipTitle", command[-1])

    def test_followup_prompt_marks_reuse_stage(self) -> None:
        task = TaskInfo(
            task_id="002",
            task_path=Path("E:/demo/.agent/tasks/task-002.md"),
            content="fix it",
        )

        prompt = task.followup_prompt

        self.assertIn("同一个 visible Claude 会话", prompt)
        self.assertIn("task-002.md", prompt)
        self.assertIn("不要重新开始新会话", prompt)
        self.assertIn("需要人工确认的交互", prompt)
        self.assertNotIn("manual approval required", prompt)
        self.assertNotIn("approval /", prompt)
        self.assertIn("此轮任务已完成，等待验收。", prompt)

    def test_initial_prompt_requires_completion_marker(self) -> None:
        task = TaskInfo(
            task_id="001",
            task_path=Path("E:/demo/.agent/tasks/task-001.md"),
            content="do work",
        )

        prompt = task.prompt

        self.assertIn("需要人工确认的交互", prompt)
        self.assertNotIn("manual approval required", prompt)
        self.assertNotIn("approval /", prompt)
        self.assertIn("此轮任务已完成，等待验收。", prompt)

    def test_build_visible_followup_command_uses_followup_prompt(self) -> None:
        task = TaskInfo(
            task_id="003",
            task_path=Path("E:/demo/.agent/tasks/task-003.md"),
            content="repair",
        )

        command = delegate._build_visible_followup_command(
            task,
            turn_index=2,
            completion_status_file="E:/demo/.agent/runs/run-001/turn-002.status.json",
        )

        self.assertEqual(command["kind"], "followup_prompt")
        self.assertEqual(command["task_id"], "003")
        self.assertEqual(command["task_path"], str(task.task_path))
        self.assertEqual(command["turn_index"], 2)
        self.assertEqual(command["completion_status_file"], "E:/demo/.agent/runs/run-001/turn-002.status.json")
        self.assertEqual(
            command["prompt"],
            task.build_followup_prompt(
                "E:/demo/.agent/runs/run-001/turn-002.status.json",
                run_id="run-001",
                turn_index=2,
            ),
        )

    def test_console_ready_check_blocks_busy_or_approval_states(self) -> None:
        ready_text = """
        Claude
        任务完成，现在停在当前会话，等待下一条指令。
        >
        ? for shortcuts
        manual mode on
        """
        busy_text = """
        Claude
        running tests
        esc to interrupt
        """
        approval_text = """
        This command requires approval
        1. Yes
        2. No
        """

        self.assertTrue(visible_worker._can_inject_reuse_prompt(ready_text))
        self.assertFalse(visible_worker._can_inject_reuse_prompt(busy_text))
        self.assertFalse(visible_worker._can_inject_reuse_prompt(approval_text))

    def test_workspace_trust_screen_has_dedicated_state_and_notice(self) -> None:
        trust_text = """
        Accessing workspace:
        E:\\demo\\project
        Quick safety check: Is this a project you created or one you trust?
        > 1. Yes, I trust this folder
          2. No, exit
        Enter to confirm
        """

        state = visible_worker._classify_console_state(
            trust_text,
            injected_at=None,
            now=10.0,
            detect_workspace_trust=True,
        )
        notice = visible_worker._build_state_notice(
            visible_worker._STATE_WAITING_WORKSPACE_TRUST,
            "E:/demo/project",
        )

        self.assertEqual(state, visible_worker._STATE_WAITING_WORKSPACE_TRUST)
        self.assertIsNotNone(notice)
        self.assertIn("先在 Claude 中选择", notice[1])
        self.assertFalse(visible_worker._looks_like_initial_prompt_ready(trust_text))

    def test_initial_prompt_ready_requires_normal_input_without_blockers(self) -> None:
        ready_text = """
        Claude Code
        >
        ? for shortcuts
        manual mode on
        """
        approval_text = """
        Bash command
        This command requires approval
        > 1. Yes
          2. No
        Esc to cancel · Tab to amend
        ? for shortcuts
        """
        working_text = """
        Thinking for 10s
        Running 1 shell command
        >
        ? for shortcuts
        """

        self.assertTrue(visible_worker._looks_like_initial_prompt_ready(ready_text))
        self.assertFalse(visible_worker._looks_like_initial_prompt_ready(approval_text))
        self.assertFalse(visible_worker._looks_like_initial_prompt_ready(working_text))

    def test_initial_prompt_ready_accepts_welcome_page_with_normal_input(self) -> None:
        ready_text = """
        Claude Code v2.1.220
        Welcome back!
        Tips for getting started
        What's new
        ❯ Try "fix typecheck errors"
        auto mode on (shift+tab to cycle)
        """

        self.assertTrue(visible_worker._looks_like_initial_prompt_ready(ready_text))

    def test_mark_initial_prompt_injected_persists_startup_marker(self) -> None:
        logger = Mock()
        meta = {"phase": "InjectingPrompt", "state": "InjectingPrompt"}
        context = {"injected_at": None}

        with patch("visible_worker.time.time", return_value=123.5):
            visible_worker._mark_initial_prompt_injected(
                logger,
                "E:/tmp/status.json",
                meta,
                context,
            )

        self.assertEqual(context["injected_at"], 123.5)
        self.assertEqual(meta["prompt_injected_at"], 123.5)
        self.assertEqual(meta["phase"], visible_worker._STATE_RUNNING)
        self.assertEqual(meta["state"], visible_worker._STATE_RUNNING)
        written = logger.write_result.call_args.args[1]
        self.assertEqual(written["prompt_injected_at"], 123.5)

    def test_initial_prompt_requires_minimum_delay_and_ready_input(self) -> None:
        ready_text = """
        Claude Code v2.1.220
        Welcome back!
        ❯ Try "fix typecheck errors"
        auto mode on (shift+tab to cycle)
        """
        trust_text = """
        Accessing workspace:
        Quick safety check: Is this a project you created or one you trust?
        > 1. Yes, I trust this folder
          2. No, exit
        Enter to confirm
        """

        self.assertFalse(
            visible_worker._initial_prompt_ready_after_delay(
                ready_text,
                started_at=100.0,
                minimum_delay=8.0,
                now=107.9,
            )
        )
        self.assertTrue(
            visible_worker._initial_prompt_ready_after_delay(
                ready_text,
                started_at=100.0,
                minimum_delay=8.0,
                now=108.0,
            )
        )
        self.assertFalse(
            visible_worker._initial_prompt_ready_after_delay(
                trust_text,
                started_at=100.0,
                minimum_delay=8.0,
                now=120.0,
            )
        )

    def test_wait_for_initial_prompt_ready_waits_through_trust_screen(self) -> None:
        trust_text = """
        Accessing workspace:
        Quick safety check: Is this a project you created or one you trust?
        1. Yes, I trust this folder
        2. No, exit
        """
        ready_text = """
        Claude Code
        >
        ? for shortcuts
        manual mode on
        """
        proc = Mock()
        proc.poll.side_effect = [None, None]
        stop_evt = Mock()
        stop_evt.is_set.return_value = False
        stop_evt.wait.return_value = False
        with patch(
            "visible_worker._read_console_tail_snapshot",
            side_effect=[{"text": trust_text}, {"text": ready_text}],
        ):
            ready = visible_worker._wait_for_initial_prompt_ready(proc, stop_evt)

        self.assertTrue(ready)
        self.assertEqual(stop_evt.wait.call_count, 1)

    def test_completed_task_state_detects_waiting_for_next_instruction(self) -> None:
        completed_text = """
        Thought for 10s, read 1 file

        • Write(acceptance-visible-reuse.txt)
          Wrote 1 line to acceptance-visible-reuse.txt
            1 version-1

        已创建 E:\\AI流程\\Agent Runtime\\acceptance-visible-reuse.txt，内容为：

        version-1

        任务完成，现在停在当前会话，等待下一条指令。
        > 
        manual mode on · ? for shortcuts · ← for agents
        """

        state = visible_worker._classify_console_state(
            completed_text,
            injected_at=1.0,
            now=10.0,
        )

        self.assertEqual(state, visible_worker._STATE_WAITING_NEXT_INSTRUCTION)

    def test_completed_task_state_detects_auto_mode_prompt(self) -> None:
        completed_text = """
        此轮任务已完成，等待验收。

        >
        auto mode on (shift+tab to cycle) · ← for agents
        """

        state = visible_worker._classify_console_state(
            completed_text,
            injected_at=time.time() - 10,
            now=time.time(),
        )

        self.assertEqual(state, visible_worker._STATE_WAITING_NEXT_INSTRUCTION)

    def test_completed_task_state_accepts_claude_unicode_prompt_cursor(self) -> None:
        completed_text = """
        ● 此轮任务已完成，等待验收。

        此轮任务已完成，等待验收。

        ❯
        ⏸ manual mode on · ? for shortcuts · ← for agents
        """

        state = visible_worker._classify_console_state(
            completed_text,
            injected_at=1.0,
            now=10.0,
        )

        self.assertEqual(state, visible_worker._STATE_WAITING_NEXT_INSTRUCTION)
        self.assertTrue(visible_worker._can_inject_reuse_prompt(completed_text))

    def test_completed_task_state_accepts_decorated_continue_prompt_line(self) -> None:
        completed_text = """
        此轮任务已完成，等待验收。

        ───────────────────────────────────────────────❯ continue
        ───────────────────────────────────────────────  ⏸ manual mode on · ? for shortcuts · ← for agents
        """

        state = visible_worker._classify_console_state(
            completed_text,
            injected_at=1.0,
            now=10.0,
        )

        self.assertEqual(state, visible_worker._STATE_WAITING_NEXT_INSTRUCTION)
        self.assertTrue(visible_worker._can_inject_reuse_prompt(completed_text))

    def test_completed_task_state_accepts_accept_edits_footer(self) -> None:
        completed_text = """
        ● 本轮任务已完成：

        1. 创建了文件 agent-retest-c-base.txt，内容为 retest-c-base。
        2. 已将状态写入 turn-001.status.json。

        此轮任务已完成，等待验收。

        ›
        accept edits on (shift+tab to cycle) · ← for agents
        """

        state = visible_worker._classify_console_state(
            completed_text,
            injected_at=1.0,
            now=10.0,
        )

        self.assertEqual(state, visible_worker._STATE_WAITING_NEXT_INSTRUCTION)
        self.assertTrue(visible_worker._can_inject_reuse_prompt(completed_text))

    def test_in_progress_prompt_echo_with_work_markers_is_not_misclassified_complete(self) -> None:
        in_progress_text = """
        ❯ 当前仍在同一个 visible Claude 会话中继续返修。请阅读 E:/AI流程/Agent Runtime/.agent/tasks/task-064.md
        后继续修改当前实现。完成本轮返修后，请在最后明确输出“此轮任务已完成，等待验收。”，并停在当前会话等待验收结果。
        此外，请在完成本轮返修后把 .agent/runs/20260709-160737-11920/turn-003.status.json 覆盖写成单行 JSON，
        内容必须包含 phase='candidate_completed' 与 task_id='064'。

        Thought for 21s, searched for 1 pattern, read 1 file
        Searching for 2 patterns…
        ✢ Cultivating… (31s · ↓ 1.2k tokens)
        ⏸ manual mode on · esc to interrupt · ← for agents
        """

        state = visible_worker._classify_console_state(
            in_progress_text,
            injected_at=1.0,
            now=10.0,
        )

        self.assertNotEqual(state, visible_worker._STATE_WAITING_NEXT_INSTRUCTION)
        self.assertFalse(visible_worker._can_inject_reuse_prompt(in_progress_text))

    def test_prompt_echo_with_completion_marker_but_without_real_completion_is_not_complete(self) -> None:
        echoed_prompt_text = """
        请阅读 E:/AI流程/Agent Runtime/.agent/tasks/task-065.md 后开始工作。
        完成本轮任务后，请在最后明确输出“此轮任务已完成，等待验收。”，并停在当前会话等待验收结果。
        此外，请在完成本轮任务后把 .agent/runs/20260709-162304-21860/turn-001.status.json 覆盖写成单行 JSON，
        内容必须包含 phase='candidate_completed' 与 task_id='065'。

        Thinking for 27s, reading 1 file…
        ✽ Slithering… (32s · ↓ 38 tokens · thinking with high effort)
        ⏸ manual mode on · esc to interrupt · ← for agents
        """

        state = visible_worker._classify_console_state(
            echoed_prompt_text,
            injected_at=1.0,
            now=10.0,
        )

        self.assertNotEqual(state, visible_worker._STATE_WAITING_NEXT_INSTRUCTION)

    def test_waiting_user_input_is_detected_from_question_without_live_activity(self) -> None:
        waiting_user_input_text = """
        我已经查看了当前项目里的登录页相关文件。
        请问这次你希望我修改的是 `frontend-demo-login.html`，还是 `task-login-page-single-html.md` 对应的目标页面？

        ❯
        ⏸ manual mode on · ? for shortcuts · ← for agents
        """

        state = visible_worker._classify_console_state(
            waiting_user_input_text,
            injected_at=1.0,
            now=10.0,
        )

        self.assertEqual(state, visible_worker._STATE_WAITING_USER_INPUT)

    def test_waiting_user_input_is_detected_from_interactive_menu_question(self) -> None:
        waiting_user_input_text = """
        我的疑问

        frontend-demo-login.html 已经存在且完整满足需求，你希望我本轮针对登录页做什么？

        ❯ 1. 保持现状，无需改动
        2. 新增功能/后端对接
        3. 重写/优化现有页面
        4. 另有其他目标
        5. Type something.
        6. Chat about this

        Enter to select · ↑/↓ to navigate · Esc to cancel
        """

        state = visible_worker._classify_console_state(
            waiting_user_input_text,
            injected_at=1.0,
            now=10.0,
        )

        self.assertEqual(state, visible_worker._STATE_WAITING_USER_INPUT)

    def test_waiting_user_input_is_detected_from_confirmation_question(self) -> None:
        waiting_user_input_text = """
        Thought for 30s, read 1 file

        ● 请确认是否继续 user-input smoke test？

        ✻ Baked for 30s

        ❯
        ⏸ manual mode on · ? for shortcuts · ← for agents
        """

        state = visible_worker._classify_console_state(
            waiting_user_input_text,
            injected_at=1.0,
            now=40.0,
        )

        self.assertEqual(state, visible_worker._STATE_WAITING_USER_INPUT)

    def test_waiting_user_input_is_detected_from_request_for_details(self) -> None:
        waiting_user_input_text = """
        我已经读完相关文件，但还缺少一个关键信息。
        请提供这次要优先修改的页面路径，或者告诉我应该从哪个入口开始。

        ❯
        ⏸ manual mode on · ? for shortcuts · ← for agents
        """

        state = visible_worker._classify_console_state(
            waiting_user_input_text,
            injected_at=1.0,
            now=12.0,
        )

        self.assertEqual(state, visible_worker._STATE_WAITING_USER_INPUT)

    def test_waiting_user_input_is_detected_from_open_ended_english_question(self) -> None:
        waiting_user_input_text = """
        I found two possible implementation paths and need your decision before I continue.
        Which file should I update first, and do you want the smaller fix or the broader refactor?

        ❯
        ⏸ manual mode on · ? for shortcuts · ← for agents
        """

        state = visible_worker._classify_console_state(
            waiting_user_input_text,
            injected_at=1.0,
            now=12.0,
        )

        self.assertEqual(state, visible_worker._STATE_WAITING_USER_INPUT)

    def test_waiting_approval_is_detected_from_read_file_menu(self) -> None:
        approval_text = """
        Read file

        Read(E:\\AI流程\\Agent Runtime\\.agent\\tasks\\task-091.md)

        Do you want to proceed?
        ❯ 1. Yes
          2. Yes, allow reading from tasks/ during this session
          3. No

        Esc to cancel · Tab to amend
        """

        state = visible_worker._classify_console_state(
            approval_text,
            injected_at=1.0,
            now=10.0,
        )

        self.assertEqual(state, visible_worker._STATE_WAITING_APPROVAL)

    def test_waiting_approval_is_detected_from_create_file_menu(self) -> None:
        approval_text = """
        Create file
        concurrent-base-01.txt

        1 base-01

        Do you want to create concurrent-base-01.txt?
        ❯ 1. Yes
          2. Yes, allow all edits during this session (shift+tab)
          3. No

        Esc to cancel · Tab to amend
        """

        state = visible_worker._classify_console_state(
            approval_text,
            injected_at=1.0,
            now=10.0,
        )

        self.assertEqual(state, visible_worker._STATE_WAITING_APPROVAL)

    def test_reuse_injection_does_not_print_runtime_line_into_claude_console(self) -> None:
        logger = Mock()
        logger.read_result.side_effect = [
            {
                "command_id": "reuse-071",
                "prompt": "followup prompt",
                "task_id": "071",
                "task_path": "E:/demo/.agent/tasks/task-071.md",
                "turn_index": 2,
                "completion_status_file": "E:/demo/.agent/runs/run-001/turn-002.status.json",
            },
            None,
        ]
        stop_evt = Mock()
        stop_evt.wait.side_effect = [False, True]
        meta = {
            "active_turn_index": 1,
            "reuse_count": 0,
            "run_id": "run-001",
            "task_id": "070",
            "task_path": "E:/demo/.agent/tasks/task-070.md",
        }
        context = {
            "injected_at": None,
            "detected_state": visible_worker._STATE_WAITING_NEXT_INSTRUCTION,
            "notified_state": visible_worker._STATE_WAITING_NEXT_INSTRUCTION,
            "last_command_id": None,
        }
        ready_snapshot = {
            "text": """
            此轮任务已完成，等待验收。

            ❯
            ⏸ manual mode on · ? for shortcuts · ← for agents
            """,
        }

        with patch("visible_worker._read_console_tail_snapshot", return_value=ready_snapshot), \
             patch("visible_worker._inject_prompt"), \
             patch("visible_worker._update_state"), \
             patch("builtins.print") as mocked_print:
            visible_worker._command_watch_loop(
                logger,
                "E:/tmp/status.json",
                "E:/tmp/command.json",
                "E:/tmp/debug.jsonl",
                stop_evt,
                meta,
                context,
            )

        mocked_print.assert_not_called()

    def test_waiting_review_notifies_again_after_reuse_round_completes(self) -> None:
        logger = Mock()
        stop_evt = Mock()
        stop_evt.wait.side_effect = [False, False, True]
        meta = {
            "run_id": "run-001",
            "task_id": "070",
            "task_path": "E:/demo/.agent/tasks/task-070.md",
            "active_task_id": "071",
            "active_task_path": "E:/demo/.agent/tasks/task-071.md",
            "active_turn_index": 2,
            "active_turn_status_file": "E:/demo/.agent/runs/run-001/turn-002.status.json",
        }
        context = {
            "injected_at": 1.0,
            "detected_state": visible_worker._STATE_WAITING_NEXT_INSTRUCTION,
            "notified_state": visible_worker._STATE_WAITING_NEXT_INSTRUCTION,
            "last_command_id": "reuse-071",
        }
        running_snapshot = {
            "text": """
            Thinking for 5s, reading 1 file…
            ⏸ manual mode on · esc to interrupt · ← for agents
            """,
        }
        completed_snapshot = {
            "text": """
            此轮任务已完成，等待验收。

            ❯
            ⏸ manual mode on · ? for shortcuts · ← for agents
            """,
        }

        with patch("visible_worker._read_console_tail_snapshot", side_effect=[running_snapshot, completed_snapshot]), \
             patch("visible_worker._write_turn_completion_sidecar", return_value={"summary": "done", "artifacts": []}), \
             patch("visible_worker._update_state"), \
             patch("visible_worker._append_tail_debug"), \
             patch("visible_worker._notify_state") as mocked_notify:
            visible_worker._state_watch_loop(
                logger,
                "E:/tmp/status.json",
                "E:/tmp/debug.jsonl",
                stop_evt,
                meta,
                context,
                "E:/demo/project",
                20.0,
            )

        mocked_notify.assert_called_once_with(visible_worker._STATE_WAITING_NEXT_INSTRUCTION, "E:/demo/project")

    def test_approval_state_still_notifies_after_startup_detect_window_expires(self) -> None:
        logger = Mock()
        stop_evt = Mock()
        stop_evt.wait.side_effect = [False, True]
        meta = {
            "run_id": "run-001",
            "task_id": "070",
            "task_path": "E:/demo/.agent/tasks/task-070.md",
            "active_task_id": "075",
            "active_task_path": "E:/demo/.agent/tasks/task-075.md",
            "active_turn_index": 3,
            "active_turn_status_file": "E:/demo/.agent/runs/run-001/turn-003.status.json",
        }
        context = {
            "injected_at": 1.0,
            "detected_state": visible_worker._STATE_RUNNING,
            "notified_state": None,
            "last_command_id": "reuse-075",
        }
        approval_snapshot = {
            "text": """
            Bash command

            date '+%Y-%m-%dT%H:%M:%S%z' | sed 's/\\(.\\{2\\}\\)$/:\\1/'
            Get current timestamp in ISO 8601 format

            sed command contains operations that require explicit approval (e.g., write commands, execute commands)

            Do you want to proceed?
            ❯ 1. Yes
              2. No

            Esc to cancel · Tab to amend · ctrl+e to explain
            """,
        }

        with patch("visible_worker._read_console_tail_snapshot", return_value=approval_snapshot), \
             patch("visible_worker._update_state") as mocked_update_state, \
             patch("visible_worker._append_tail_debug"), \
             patch("visible_worker._notify_state") as mocked_notify, \
             patch("visible_worker.time.time", side_effect=[100.0, 200.0, 200.0]):
            visible_worker._state_watch_loop(
                logger,
                "E:/tmp/status.json",
                "E:/tmp/debug.jsonl",
                stop_evt,
                meta,
                context,
                "E:/demo/project",
                20.0,
            )

        mocked_update_state.assert_called_once()
        self.assertEqual(mocked_update_state.call_args.args[3], visible_worker._STATE_WAITING_APPROVAL)
        mocked_notify.assert_called_once_with(visible_worker._STATE_WAITING_APPROVAL, "E:/demo/project")

    def test_running_stall_triggers_warning_after_60_seconds(self) -> None:
        logger = Mock()
        stop_evt = Mock()
        stop_evt.wait.side_effect = [False, False, True]
        meta = {"task_id": "101", "task_path": "E:/demo/.agent/tasks/task-101.md"}
        context = {
            "injected_at": 1.0,
            "detected_state": visible_worker._STATE_RUNNING,
            "notified_state": None,
            "last_command_id": None,
            "last_state_change_at": 100.0,
            "last_tail_signature": "thinking for 90s\nstill working...\n⏸ manual mode on · esc to interrupt · ← for agents",
            "last_tail_change_at": 100.0,
            "last_warning_at": None,
            "last_warning_key": None,
        }
        running_snapshot = {
            "text": """
            Thinking for 90s
            still working...
            ⏸ manual mode on · esc to interrupt · ← for agents
            """,
        }
        context["last_tail_signature"] = visible_worker._normalize_console_text(running_snapshot["text"])

        with patch("visible_worker._read_console_tail_snapshot", return_value=running_snapshot), \
             patch("visible_worker._update_state") as mocked_update_state, \
             patch("visible_worker._append_tail_debug"), \
             patch("visible_worker._notify_warning") as mocked_warning, \
             patch("visible_worker.time.time", side_effect=[161.0, 161.0, 161.0, 161.0, 161.0]):
            visible_worker._state_watch_loop(
                logger,
                "E:/tmp/status.json",
                "E:/tmp/debug.jsonl",
                stop_evt,
                meta,
                context,
                "E:/demo/project",
                20.0,
            )

        mocked_update_state.assert_not_called()
        mocked_warning.assert_called_once_with("RunningStalled", "E:/demo/project")

    def test_waiting_approval_rewarns_after_30_seconds(self) -> None:
        logger = Mock()
        stop_evt = Mock()
        stop_evt.wait.side_effect = [False, False, True]
        meta = {"task_id": "102", "task_path": "E:/demo/.agent/tasks/task-102.md"}
        context = {
            "injected_at": 1.0,
            "detected_state": visible_worker._STATE_WAITING_APPROVAL,
            "notified_state": visible_worker._STATE_WAITING_APPROVAL,
            "last_command_id": None,
            "last_state_change_at": 100.0,
            "last_tail_signature": "approval-tail",
            "last_tail_change_at": 100.0,
            "last_warning_at": None,
            "last_warning_key": None,
        }
        approval_snapshot = {
            "text": """
            Read file
            Do you want to proceed?
            ❯ 1. Yes
              2. No
            Esc to cancel · Tab to amend
            """,
        }

        with patch("visible_worker._read_console_tail_snapshot", return_value=approval_snapshot), \
             patch("visible_worker._update_state") as mocked_update_state, \
             patch("visible_worker._append_tail_debug"), \
             patch("visible_worker._notify_state") as mocked_notify, \
             patch("visible_worker._notify_warning") as mocked_warning, \
             patch("visible_worker.time.time", side_effect=[131.0, 131.0, 131.0, 131.0, 131.0]):
            visible_worker._state_watch_loop(
                logger,
                "E:/tmp/status.json",
                "E:/tmp/debug.jsonl",
                stop_evt,
                meta,
                context,
                "E:/demo/project",
                20.0,
            )

        mocked_update_state.assert_not_called()
        mocked_notify.assert_not_called()
        mocked_warning.assert_called_once_with(visible_worker._STATE_WAITING_APPROVAL, "E:/demo/project")

    def test_warning_is_throttled_within_60_seconds_for_same_state(self) -> None:
        logger = Mock()
        stop_evt = Mock()
        stop_evt.wait.side_effect = [False, False, True]
        meta = {"task_id": "103", "task_path": "E:/demo/.agent/tasks/task-103.md"}
        context = {
            "injected_at": 1.0,
            "detected_state": visible_worker._STATE_WAITING_USER_INPUT,
            "notified_state": visible_worker._STATE_WAITING_USER_INPUT,
            "last_command_id": None,
            "last_state_change_at": 100.0,
            "last_tail_signature": "input-tail",
            "last_tail_change_at": 100.0,
            "last_warning_at": 150.0,
            "last_warning_key": visible_worker._STATE_WAITING_USER_INPUT,
        }
        input_snapshot = {
            "text": """
            请提供你希望优先修改的文件路径。
            ❯
            ⏸ manual mode on · ? for shortcuts · ← for agents
            """,
        }

        with patch("visible_worker._read_console_tail_snapshot", return_value=input_snapshot), \
             patch("visible_worker._update_state") as mocked_update_state, \
             patch("visible_worker._append_tail_debug"), \
             patch("visible_worker._notify_state") as mocked_notify, \
             patch("visible_worker._notify_warning") as mocked_warning, \
             patch("visible_worker.time.time", side_effect=[190.0, 190.0, 190.0, 190.0, 190.0]):
            visible_worker._state_watch_loop(
                logger,
                "E:/tmp/status.json",
                "E:/tmp/debug.jsonl",
                stop_evt,
                meta,
                context,
                "E:/demo/project",
                20.0,
            )

        mocked_update_state.assert_not_called()
        mocked_notify.assert_not_called()
        mocked_warning.assert_not_called()


if __name__ == "__main__":
    unittest.main()
