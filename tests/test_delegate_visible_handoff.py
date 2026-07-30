import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
import io
import json
import subprocess
import sys
from contextlib import redirect_stdout

import delegate
from logger import Logger
from task_manager import TaskManager


class DelegateVisibleHandoffTests(unittest.TestCase):
    def test_workspace_is_trusted_reads_existing_project_without_writing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            project.mkdir()
            state_file = root / ".claude.json"
            original = json.dumps(
                {"projects": {str(project): {"hasTrustDialogAccepted": True}}},
                separators=(",", ":"),
            )
            state_file.write_text(original, encoding="utf-8")

            with patch("delegate._claude_user_state_file", return_value=state_file):
                trusted, message = delegate._workspace_is_trusted(str(project))

            self.assertTrue(trusted)
            self.assertIn("已被 Claude 标记为受信任", message)
            self.assertEqual(state_file.read_text(encoding="utf-8"), original)

    def test_workspace_is_trusted_treats_untrusted_project_as_false_without_writing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            project.mkdir()
            state_file = root / ".claude.json"
            original = json.dumps({"projects": {str(project): {"hasTrustDialogAccepted": False}}})
            state_file.write_text(original, encoding="utf-8")

            with patch("delegate._claude_user_state_file", return_value=state_file):
                trusted, message = delegate._workspace_is_trusted(str(project))

            self.assertFalse(trusted)
            self.assertIn("尚未通过", message)
            self.assertEqual(state_file.read_text(encoding="utf-8"), original)

    def test_workspace_is_trusted_supports_equivalent_path_format(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            project.mkdir()
            state_file = root / ".claude.json"
            alternate = str(project).replace("\\", "/")
            original = json.dumps({"projects": {alternate: {"hasTrustDialogAccepted": True}}})
            state_file.write_text(original, encoding="utf-8")

            with patch("delegate._claude_user_state_file", return_value=state_file):
                trusted, _ = delegate._workspace_is_trusted(str(project))

            self.assertTrue(trusted)
            self.assertEqual(state_file.read_text(encoding="utf-8"), original)

    def test_workspace_is_trusted_keeps_invalid_state_file_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            project.mkdir()
            state_file = root / ".claude.json"
            original = "{not valid json"
            state_file.write_text(original, encoding="utf-8")

            with patch("delegate._claude_user_state_file", return_value=state_file):
                trusted, message = delegate._workspace_is_trusted(str(project))

            self.assertFalse(trusted)
            self.assertIn("无法读取", message)
            self.assertEqual(state_file.read_text(encoding="utf-8"), original)

    def test_configure_claude_auto_permissions_merges_existing_settings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings_file = Path(tmp) / "settings.json"
            settings_file.write_text(
                json.dumps({"theme": "dark", "permissions": {"ask": ["Bash(custom *)"]}}),
                encoding="utf-8",
            )
            with patch("delegate._claude_settings_file", return_value=settings_file):
                configured, _ = delegate._configure_claude_auto_permissions()

            self.assertTrue(configured)
            settings = json.loads(settings_file.read_text(encoding="utf-8"))
            self.assertEqual(settings["theme"], "dark")
            self.assertEqual(settings["permissions"]["defaultMode"], "auto")
            self.assertIn("Bash(custom *)", settings["permissions"]["ask"])
            self.assertIn("Bash(git push *)", settings["permissions"]["ask"])
            self.assertTrue(settings["autoMode"]["classifyAllShell"])

    def test_configure_claude_auto_permissions_does_not_overwrite_invalid_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings_file = Path(tmp) / "settings.json"
            original = "{invalid json"
            settings_file.write_text(original, encoding="utf-8")
            with patch("delegate._claude_settings_file", return_value=settings_file):
                configured, message = delegate._configure_claude_auto_permissions()

            self.assertFalse(configured)
            self.assertIn("无法更新", message)
            self.assertEqual(settings_file.read_text(encoding="utf-8"), original)

    def test_select_claude_effort_uses_deterministic_levels_and_explicit_override(self) -> None:
        self.assertEqual(delegate._select_claude_effort("修复 README 拼写")[0], "low")
        self.assertEqual(delegate._select_claude_effort("实现一个普通页面")[0], "medium")
        self.assertEqual(delegate._select_claude_effort("跨模块排查性能回归并完成全量验证")[0], "high")
        self.assertEqual(delegate._select_claude_effort("设计认证权限迁移方案")[0], "xhigh")
        self.assertEqual(delegate._select_claude_effort("修复 README", "max")[0], "max")
        self.assertEqual(delegate._claude_command_with_effort("claude", "medium"), "claude --effort medium")
        self.assertEqual(
            delegate._claude_command_with_effort("claude --effort high", "medium"),
            "claude --effort high",
        )

    def test_visible_registry_file_is_isolated_by_project_dir(self) -> None:
        lock_a = delegate._visible_registry_file("E:/demo/project-a")
        lock_b = delegate._visible_registry_file("E:/demo/project-b")

        self.assertNotEqual(lock_a, lock_b)

    def test_create_visible_run_context_uses_project_runs_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project_dir = str(Path(tmp) / "project-x")
            Path(project_dir).mkdir(parents=True, exist_ok=True)

            run_id, run_dir = delegate._create_visible_run_context(project_dir)

            self.assertEqual(run_dir.parent.parent.resolve(), (Path(project_dir) / ".agent").resolve())
            self.assertEqual(run_dir.name, run_id)
            self.assertTrue((run_dir / "meta.json").exists())

    def test_task_manager_create_task_returns_absolute_task_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = os.getcwd()
            try:
                os.chdir(tmp)
                manager = TaskManager()
                task = manager.create_task("smoke test")
            finally:
                os.chdir(cwd)

            self.assertTrue(task.task_path.is_absolute())

    def test_read_visible_sessions_keeps_multiple_active_sessions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            logger = Logger()
            project_dir = str(Path(tmp) / "project")
            Path(project_dir).mkdir(parents=True, exist_ok=True)
            registry_file = delegate._visible_registry_file(project_dir)
            status_a = str(Path(tmp) / "status-a.json")
            status_b = str(Path(tmp) / "status-b.json")
            logger.write_result(
                status_a,
                {
                    "pid": 2001,
                    "state": "Running",
                    "heartbeat_at": time.time(),
                    "active_task_id": "101",
                    "active_task_path": "E:/demo/.agent/tasks/task-101.md",
                },
            )
            logger.write_result(
                status_b,
                {
                    "pid": 2002,
                    "state": "WaitingNextInstruction",
                    "heartbeat_at": time.time(),
                    "active_task_id": "102",
                    "active_task_path": "E:/demo/.agent/tasks/task-102.md",
                },
            )
            logger.write_result(
                registry_file,
                {
                    "project_dir": project_dir,
                    "sessions": [
                        {
                            "session_id": "visible-01",
                            "status_file": status_a,
                            "command_file": "E:/tmp/command-a.json",
                            "run_id": "run-101",
                            "run_dir": "E:/demo/.agent/runs/run-101",
                            "created_at": time.time(),
                        },
                        {
                            "session_id": "visible-02",
                            "status_file": status_b,
                            "command_file": "E:/tmp/command-b.json",
                            "run_id": "run-102",
                            "run_dir": "E:/demo/.agent/runs/run-102",
                            "created_at": time.time(),
                        },
                    ],
                },
            )

            with patch("delegate._pid_is_alive", return_value=True):
                sessions = delegate._read_visible_sessions(project_dir)

            self.assertEqual([item["session_id"] for item in sessions], ["visible-01", "visible-02"])

    def test_read_visible_sessions_keeps_recent_starting_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            logger = Logger()
            project_dir = str(Path(tmp) / "project")
            Path(project_dir).mkdir(parents=True, exist_ok=True)
            registry_file = delegate._visible_registry_file(project_dir)
            status_file = str(Path(tmp) / "status-starting.json")
            logger.write_result(
                registry_file,
                {
                    "project_dir": project_dir,
                    "sessions": [
                        {
                            "session_id": "visible-01",
                            "status_file": status_file,
                            "command_file": "E:/tmp/command-starting.json",
                            "task_path": "E:/demo/.agent/tasks/task-103.md",
                            "run_id": "run-103",
                            "run_dir": "E:/demo/.agent/runs/run-103",
                            "created_at": time.time(),
                        },
                    ],
                },
            )

            sessions = delegate._read_visible_sessions(project_dir)

            self.assertEqual(len(sessions), 1)
            self.assertEqual(sessions[0]["session_id"], "visible-01")
            self.assertEqual(sessions[0]["state"], "Starting")
            self.assertEqual(sessions[0]["task_id"], "103")

    def test_reserve_visible_session_allocates_distinct_ids_from_registry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project_dir = str(Path(tmp) / "project")
            Path(project_dir).mkdir(parents=True, exist_ok=True)

            first = delegate._reserve_visible_session(
                project_dir,
                requested_session_id=None,
                status_file="E:/tmp/status-1.json",
                command_file="E:/tmp/command-1.json",
                task_path="E:/tmp/task-1.md",
                run_id="run-1",
                run_dir="E:/tmp/run-1",
            )
            second = delegate._reserve_visible_session(
                project_dir,
                requested_session_id=None,
                status_file="E:/tmp/status-2.json",
                command_file="E:/tmp/command-2.json",
                task_path="E:/tmp/task-2.md",
                run_id="run-2",
                run_dir="E:/tmp/run-2",
            )

            payload = delegate._read_visible_registry_payload(project_dir)
            sessions = payload.get("sessions", []) if isinstance(payload, dict) else []

            self.assertEqual(first, "visible-01")
            self.assertEqual(second, "visible-02")
            self.assertEqual(len(sessions), 2)

    def test_upsert_visible_session_is_safe_under_parallel_processes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project_dir = Path(tmp) / "project"
            project_dir.mkdir(parents=True, exist_ok=True)
            script = Path(tmp) / "upsert_session.py"
            script.write_text(
                """
import sys
from pathlib import Path
sys.path.insert(0, r"E:\\AI流程\\Agent Runtime")
import delegate

project_dir = sys.argv[1]
session_id = sys.argv[2]
idx = session_id.split("-")[-1]
delegate._upsert_visible_session(
    project_dir,
    session_id=session_id,
    status_file=f"E:/tmp/status-{idx}.json",
    command_file=f"E:/tmp/command-{idx}.json",
    task_path=f"E:/tmp/task-{idx}.md",
    run_id=f"run-{idx}",
    run_dir=f"E:/tmp/run-{idx}",
)
                """.strip(),
                encoding="utf-8",
            )

            proc_a = subprocess.Popen(
                [sys.executable, str(script), str(project_dir), "visible-01"],
                cwd="E:\\AI流程\\Agent Runtime",
            )
            proc_b = subprocess.Popen(
                [sys.executable, str(script), str(project_dir), "visible-02"],
                cwd="E:\\AI流程\\Agent Runtime",
            )
            self.assertEqual(proc_a.wait(timeout=30), 0)
            self.assertEqual(proc_b.wait(timeout=30), 0)

            payload = delegate._read_visible_registry_payload(str(project_dir))
            sessions = payload.get("sessions", []) if isinstance(payload, dict) else []
            session_ids = sorted(
                str(item.get("session_id", ""))
                for item in sessions
                if isinstance(item, dict)
            )

            self.assertEqual(session_ids, ["visible-01", "visible-02"])

    def test_main_lists_visible_sessions(self) -> None:
        sessions = [
            {
                "session_id": "visible-01",
                "state": "WaitingNextInstruction",
                "task_id": "081",
                "task_path": "E:/demo/.agent/tasks/task-081.md",
                "run_id": "run-081",
            },
            {
                "session_id": "visible-02",
                "state": "WaitingUserApproval",
                "task_id": "082",
                "task_path": "E:/demo/.agent/tasks/task-082.md",
                "run_id": "run-082",
            },
        ]

        with patch("delegate._read_visible_sessions", return_value=sessions):
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                exit_code = delegate.main(["--project", "E:/demo/project", "--list-visible-sessions"])

        self.assertEqual(exit_code, 0)
        output = stdout.getvalue()
        self.assertIn("visible-01", output)
        self.assertIn("WaitingNextInstruction", output)
        self.assertIn("visible-02", output)
        self.assertIn("WaitingUserApproval", output)

    def test_main_lists_empty_visible_sessions(self) -> None:
        with patch("delegate._read_visible_sessions", return_value=[]):
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                exit_code = delegate.main(["--project", "E:/demo/project", "--list-visible-sessions"])

        self.assertEqual(exit_code, 0)
        self.assertIn("当前没有活动中的 visible 会话", stdout.getvalue())

    def test_main_wait_visible_session_does_not_require_task(self) -> None:
        with patch("delegate._wait_for_visible_session", return_value=0) as wait_visible:
            exit_code = delegate.main(
                [
                    "--project", "E:/demo/project",
                    "--wait-visible-session",
                    "--session-id", "visible-01",
                ]
            )

        self.assertEqual(exit_code, 0)
        wait_visible.assert_called_once()
        self.assertEqual(wait_visible.call_args.kwargs["until"], "review")

    def test_resolve_visible_wait_target_uses_only_active_session_by_default(self) -> None:
        sessions = [
            {
                "session_id": "visible-01",
                "state": "Running",
                "task_id": "081",
                "task_path": "E:/demo/.agent/tasks/task-081.md",
                "status_file": "E:/tmp/status-a.json",
                "run_id": "run-081",
                "run_dir": "E:/demo/.agent/runs/run-081",
            }
        ]

        with patch("delegate._read_visible_sessions", return_value=sessions):
            target, message = delegate._resolve_visible_wait_target("E:/demo/project", session_id=None, run_id=None)

        self.assertEqual(message, "")
        self.assertIsNotNone(target)
        self.assertEqual(target["session_id"], "visible-01")

    def test_resolve_visible_wait_target_requires_selector_when_multiple_sessions(self) -> None:
        sessions = [
            {"session_id": "visible-01", "run_id": "run-081"},
            {"session_id": "visible-02", "run_id": "run-082"},
        ]

        with patch("delegate._read_visible_sessions", return_value=sessions):
            target, message = delegate._resolve_visible_wait_target("E:/demo/project", session_id=None, run_id=None)

        self.assertIsNone(target)
        self.assertIn("多个活动 visible 会话", message)

    def test_wait_for_worker_result_returns_early_on_waiting_next_instruction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            logger = Logger()
            result_file = str(Path(tmp) / "result.json")
            status_file = str(Path(tmp) / "status.json")
            logger.write_result(
                status_file,
                {
                    "pid": 12345,
                    "task_id": "055",
                    "task_path": "E:/demo/.agent/tasks/task-055.md",
                    "state": "WaitingNextInstruction",
                    "phase": "WaitingNextInstruction",
                    "heartbeat_at": time.time(),
                    "active_task_id": "055",
                    "active_task_path": "E:/demo/.agent/tasks/task-055.md",
                },
            )

            with patch("delegate._pid_is_alive", return_value=True):
                exit_code = delegate._wait_for_worker_result(result_file, status_file)

            self.assertEqual(exit_code, 0)
            self.assertFalse(Path(result_file).exists())
            self.assertTrue(Path(status_file).exists())

    def test_wait_for_worker_result_keeps_waiting_for_running_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            logger = Logger()
            result_file = str(Path(tmp) / "result.json")
            status_file = str(Path(tmp) / "status.json")
            logger.write_result(
                status_file,
                {
                    "pid": 12345,
                    "task_id": "056",
                    "task_path": "E:/demo/.agent/tasks/task-056.md",
                    "state": "Running",
                    "phase": "Running",
                    "heartbeat_at": time.time(),
                },
            )
            logger.write_result(
                result_file,
                {
                    "exit_code": 0,
                    "task_id": "056",
                    "task_path": "E:/demo/.agent/tasks/task-056.md",
                    "duration": 1.2,
                    "state": "Exit",
                    "summary": "done",
                },
            )

            with patch("delegate._pid_is_alive", return_value=True):
                exit_code = delegate._wait_for_worker_result(result_file, status_file)

            self.assertEqual(exit_code, 0)
            self.assertFalse(Path(result_file).exists())

    def test_wait_for_worker_result_returns_early_on_waiting_user_input(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            logger = Logger()
            result_file = str(Path(tmp) / "result.json")
            status_file = str(Path(tmp) / "status.json")
            logger.write_result(
                status_file,
                {
                    "pid": 12345,
                    "task_id": "057",
                    "task_path": "E:/demo/.agent/tasks/task-057.md",
                    "state": "WaitingUserInput",
                    "phase": "WaitingUserInput",
                    "latest_summary": "Claude 正在等待你确认是否保留现有登录页布局？",
                    "heartbeat_at": time.time(),
                    "active_task_id": "057",
                    "active_task_path": "E:/demo/.agent/tasks/task-057.md",
                },
            )

            with patch("delegate._pid_is_alive", return_value=True), \
                 patch("delegate._print_result_block") as print_block:
                exit_code = delegate._wait_for_worker_result(result_file, status_file)

            self.assertEqual(exit_code, 0)
            self.assertFalse(Path(result_file).exists())
            self.assertTrue(Path(status_file).exists())
            self.assertEqual(
                print_block.call_args.kwargs["summary"],
                "Claude 正在等待你确认是否保留现有登录页布局？",
            )

    def test_wait_for_worker_result_returns_early_on_waiting_user_approval(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            logger = Logger()
            result_file = str(Path(tmp) / "result.json")
            status_file = str(Path(tmp) / "status.json")
            logger.write_result(
                status_file,
                {
                    "pid": 12345,
                    "task_id": "058",
                    "task_path": "E:/demo/.agent/tasks/task-058.md",
                    "state": "WaitingUserApproval",
                    "phase": "WaitingUserApproval",
                    "latest_summary": "Claude 正在等待你批准创建 visible-phase-c-handoff.txt。",
                    "heartbeat_at": time.time(),
                    "active_task_id": "058",
                    "active_task_path": "E:/demo/.agent/tasks/task-058.md",
                },
            )

            with patch("delegate._pid_is_alive", return_value=True), \
                 patch("delegate._print_result_block") as print_block:
                exit_code = delegate._wait_for_worker_result(result_file, status_file)

            self.assertEqual(exit_code, 0)
            self.assertEqual(
                print_block.call_args.kwargs["summary"],
                "Claude 正在等待你批准创建 visible-phase-c-handoff.txt。",
            )

    def test_wait_for_visible_session_returns_review_after_state_reverts_to_running(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            logger = Logger()
            status_file = str(Path(tmp) / "status.json")
            turn_status = Path(tmp) / "turn-001.status.json"
            turn_status.write_text(
                json.dumps(
                    {
                        "run_id": "run-130",
                        "phase": "completed_waiting_review",
                        "task_id": "130",
                        "turn_index": 1,
                        "waiting_for": "review",
                        "summary": "等待命令已观察到完成",
                        "artifacts": ["done.txt"],
                        "written_at": time.time(),
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            logger.write_result(
                status_file,
                {
                    "pid": 12345,
                    "session_id": "visible-01",
                    "run_id": "run-130",
                    "task_id": "130",
                    "task_path": "E:/demo/.agent/tasks/task-130.md",
                    "active_task_id": "130",
                    "active_task_path": "E:/demo/.agent/tasks/task-130.md",
                    "active_turn_index": 1,
                    "active_turn_status_file": str(turn_status),
                    "state": "Running",
                    "phase": "Running",
                    "heartbeat_at": time.time(),
                },
            )
            session = {
                "session_id": "visible-01",
                "state": "Running",
                "task_id": "130",
                "task_path": "E:/demo/.agent/tasks/task-130.md",
                "status_file": status_file,
                "run_id": "run-130",
                "run_dir": "E:/demo/.agent/runs/run-130",
            }

            with patch("delegate._read_visible_sessions", return_value=[session]), \
                 patch("delegate._pid_is_alive", return_value=True):
                exit_code = delegate._wait_for_visible_session(
                    "E:/demo/project",
                    session_id="visible-01",
                    run_id=None,
                    until="review",
                    timeout_seconds=5.0,
                    poll_interval=0.2,
                )

            self.assertEqual(exit_code, 0)

    def test_wait_for_visible_session_returns_approval_when_requested(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            logger = Logger()
            status_file = str(Path(tmp) / "status.json")
            logger.write_result(
                status_file,
                {
                    "pid": 12345,
                    "session_id": "visible-01",
                    "run_id": "run-131",
                    "task_id": "131",
                    "task_path": "E:/demo/.agent/tasks/task-131.md",
                    "active_task_id": "131",
                    "active_task_path": "E:/demo/.agent/tasks/task-131.md",
                    "state": "WaitingUserApproval",
                    "phase": "WaitingUserApproval",
                    "latest_summary": "Claude 正在等待批准。",
                    "heartbeat_at": time.time(),
                },
            )
            session = {
                "session_id": "visible-01",
                "state": "WaitingUserApproval",
                "task_id": "131",
                "task_path": "E:/demo/.agent/tasks/task-131.md",
                "status_file": status_file,
                "run_id": "run-131",
                "run_dir": "E:/demo/.agent/runs/run-131",
            }

            with patch("delegate._read_visible_sessions", return_value=[session]), \
                 patch("delegate._pid_is_alive", return_value=True):
                exit_code = delegate._wait_for_visible_session(
                    "E:/demo/project",
                    session_id="visible-01",
                    run_id=None,
                    until="approval",
                    timeout_seconds=5.0,
                    poll_interval=0.2,
                )

            self.assertEqual(exit_code, 0)

    def test_wait_for_visible_session_times_out_when_only_approval_seen_but_waiting_for_review(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            logger = Logger()
            status_file = str(Path(tmp) / "status.json")
            logger.write_result(
                status_file,
                {
                    "pid": 12345,
                    "session_id": "visible-01",
                    "run_id": "run-132",
                    "task_id": "132",
                    "task_path": "E:/demo/.agent/tasks/task-132.md",
                    "active_task_id": "132",
                    "active_task_path": "E:/demo/.agent/tasks/task-132.md",
                    "state": "WaitingUserApproval",
                    "phase": "WaitingUserApproval",
                    "latest_summary": "Claude 正在等待批准。",
                    "heartbeat_at": time.time(),
                },
            )
            session = {
                "session_id": "visible-01",
                "state": "WaitingUserApproval",
                "task_id": "132",
                "task_path": "E:/demo/.agent/tasks/task-132.md",
                "status_file": status_file,
                "run_id": "run-132",
                "run_dir": "E:/demo/.agent/runs/run-132",
            }

            with patch("delegate._read_visible_sessions", return_value=[session]), \
                 patch("delegate._pid_is_alive", return_value=True), \
                 patch("delegate.time.sleep", return_value=None):
                exit_code = delegate._wait_for_visible_session(
                    "E:/demo/project",
                    session_id="visible-01",
                    run_id=None,
                    until="review",
                    timeout_seconds=0.01,
                    poll_interval=0.2,
                )

            self.assertEqual(exit_code, 3)

    def test_wait_for_visible_session_does_not_return_review_while_still_running_with_sidecar(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            logger = Logger()
            status_file = str(Path(tmp) / "status.json")
            turn_status = Path(tmp) / "turn-001.status.json"
            turn_status.write_text(
                json.dumps(
                    {
                        "run_id": "run-133",
                        "phase": "candidate_completed",
                        "task_id": "133",
                        "turn_index": 1,
                        "waiting_for": "review",
                        "summary": "sidecar 已写，但会话尚未停下",
                        "written_at": time.time(),
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            logger.write_result(
                status_file,
                {
                    "pid": 12345,
                    "session_id": "visible-01",
                    "run_id": "run-133",
                    "task_id": "133",
                    "task_path": "E:/demo/.agent/tasks/task-133.md",
                    "active_task_id": "133",
                    "active_task_path": "E:/demo/.agent/tasks/task-133.md",
                    "active_turn_index": 1,
                    "active_turn_status_file": str(turn_status),
                    "state": "Running",
                    "phase": "Running",
                    "heartbeat_at": time.time(),
                },
            )
            session = {
                "session_id": "visible-01",
                "state": "Running",
                "task_id": "133",
                "task_path": "E:/demo/.agent/tasks/task-133.md",
                "status_file": status_file,
                "run_id": "run-133",
                "run_dir": "E:/demo/.agent/runs/run-133",
            }

            with patch("delegate._read_visible_sessions", return_value=[session]), \
                 patch("delegate._pid_is_alive", return_value=True), \
                 patch("delegate.time.sleep", return_value=None):
                exit_code = delegate._wait_for_visible_session(
                    "E:/demo/project",
                    session_id="visible-01",
                    run_id=None,
                    until="review",
                    timeout_seconds=0.01,
                    poll_interval=0.2,
                )

            self.assertEqual(exit_code, 3)

    def test_wait_for_visible_session_ready_returns_on_running_started_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            logger = Logger()
            result_file = str(Path(tmp) / "result.json")
            status_file = str(Path(tmp) / "status.json")
            logger.write_result(
                status_file,
                {
                    "pid": 12345,
                    "claude_pid": 22345,
                    "session_id": "visible-01",
                    "run_id": "run-120",
                    "task_id": "120",
                    "task_path": "E:/demo/.agent/tasks/task-120.md",
                    "state": "Running",
                    "phase": "Running",
                    "prompt_injected_at": time.time(),
                    "heartbeat_at": time.time(),
                    "active_task_id": "120",
                    "active_task_path": "E:/demo/.agent/tasks/task-120.md",
                },
            )

            with patch("delegate._pid_is_alive", return_value=True), \
                 patch("delegate._print_result_block") as print_block:
                exit_code = delegate._wait_for_visible_session_ready(result_file, status_file)

            self.assertEqual(exit_code, 0)
            self.assertIn("完成首轮任务注入", print_block.call_args.kwargs["summary"])
            self.assertEqual(print_block.call_args.kwargs["extra"]["Session"], "visible-01")
            self.assertIn("PromptInjectedAt", print_block.call_args.kwargs["extra"])

    def test_wait_for_visible_session_ready_warns_when_prompt_not_injected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            logger = Logger()
            result_file = str(Path(tmp) / "result.json")
            status_file = str(Path(tmp) / "status.json")
            logger.write_result(
                status_file,
                {
                    "pid": 12345,
                    "claude_pid": 22345,
                    "session_id": "visible-01",
                    "run_id": "run-121",
                    "task_id": "121",
                    "task_path": "E:/demo/.agent/tasks/task-121.md",
                    "state": "Running",
                    "phase": "Running",
                    "prompt_injected_at": 0,
                    "heartbeat_at": time.time(),
                    "active_task_id": "121",
                    "active_task_path": "E:/demo/.agent/tasks/task-121.md",
                },
            )

            with patch("delegate._CHILD_STARTUP_GRACE", 0.01), \
                 patch("delegate._pid_is_alive", return_value=True), \
                 patch("delegate._print_result_block") as print_block:
                exit_code = delegate._wait_for_visible_session_ready(result_file, status_file)

            self.assertEqual(exit_code, 2)
            self.assertIn("未确认首轮任务注入", print_block.call_args.kwargs["summary"])
            self.assertIn("手动运行 claude 完成一次信任", print_block.call_args.kwargs["summary"])
            self.assertEqual(print_block.call_args.kwargs["extra"]["State"], "PromptNotInjected")
            self.assertTrue(Path(status_file).exists())

    def test_launch_visible_mode_with_session_id_reuses_target_session(self) -> None:
        args = delegate.build_parser().parse_args(
            [
                "--task", "修复 sidecar 结果摘要",
                "--project", "E:/demo/project",
                "--mode", "visible",
                "--session-id", "visible-02",
            ]
        )
        existing = [
            {
                "session_id": "visible-01",
                "state": "WaitingNextInstruction",
                "task_id": "087",
                "task_path": "E:/demo/.agent/tasks/task-087.md",
                "status_file": "E:/tmp/status-a.json",
                "command_file": "E:/tmp/command-a.json",
                "run_id": "run-087",
                "run_dir": "E:/demo/.agent/runs/run-087",
            },
            {
                "session_id": "visible-02",
                "state": "WaitingNextInstruction",
                "task_id": "088",
                "task_path": "E:/demo/.agent/tasks/task-088.md",
                "status_file": "E:/tmp/status-b.json",
                "command_file": "E:/tmp/command-b.json",
                "run_id": "run-088",
                "run_dir": "E:/demo/.agent/runs/run-088",
            },
        ]
        fake_task = Mock()
        fake_task.task_path = Path("E:/demo/.agent/tasks/task-089.md")

        with patch("delegate._read_visible_sessions", return_value=existing), \
             patch("delegate._queue_visible_followup", return_value=(True, "reuse-089")), \
             patch("delegate.TaskManager.create_task", return_value=fake_task), \
             patch("delegate._create_visible_run_context") as create_run:
            exit_code = delegate.launch_visible_mode(args)

        self.assertEqual(exit_code, 0)
        create_run.assert_not_called()

    def test_launch_visible_mode_without_session_id_creates_new_session(self) -> None:
        args = delegate.build_parser().parse_args(
            [
                "--task", "为当前项目再开一个 worker",
                "--project", "E:/demo/project-a",
                "--mode", "visible",
                "--no-new-tab",
            ]
        )
        fake_task = Mock()
        fake_task.task_path = Path("E:/demo/.agent/tasks/task-090.md")
        existing = [
            {
                "session_id": "visible-01",
                "state": "WaitingNextInstruction",
                "task_id": "089",
                "task_path": "E:/demo/.agent/tasks/task-089.md",
                "status_file": "E:/tmp/status-a.json",
                "command_file": "E:/tmp/command-a.json",
                "run_id": "run-089",
                "run_dir": "E:/demo/project-a/.agent/runs/run-089",
            }
        ]

        with patch("delegate._read_visible_sessions", return_value=existing), \
             patch("delegate.TaskManager.create_task", return_value=fake_task), \
             patch("delegate._create_visible_ipc_files", return_value=("E:/tmp/result.json", "E:/tmp/status.json", "E:/tmp/command.json")), \
             patch("delegate._create_visible_run_context", return_value=("run-090", Path("E:/demo/project-a/.agent/runs/run-090"))) as create_run, \
             patch("delegate._reserve_visible_session", return_value="visible-02") as reserve_session, \
             patch("delegate._queue_visible_followup") as queue_followup, \
             patch("delegate.Path.is_dir", return_value=True), \
             patch("visible_worker.main", return_value=0) as visible_main:
            exit_code = delegate.launch_visible_mode(args)

        self.assertEqual(exit_code, 0)
        create_run.assert_called_once()
        reserve_session.assert_called_once()
        queue_followup.assert_not_called()
        visible_main.assert_called_once()

    def test_launch_visible_mode_passes_absolute_task_file_for_other_project(self) -> None:
        args = delegate.build_parser().parse_args(
            [
                "--task", "跨项目启动测试",
                "--project", "E:/demo/project-b",
                "--mode", "visible",
                "--no-new-tab",
            ]
        )
        fake_task = Mock()
        fake_task.task_path = Path(".agent/tasks/task-091.md").resolve()

        with patch("delegate._read_visible_sessions", return_value=[]), \
             patch("delegate.TaskManager.create_task", return_value=fake_task), \
             patch("delegate._create_visible_ipc_files", return_value=("E:/tmp/result.json", "E:/tmp/status.json", "E:/tmp/command.json")), \
             patch("delegate._create_visible_run_context", return_value=("run-091", Path("E:/demo/project-b/.agent/runs/run-091"))), \
             patch("delegate._reserve_visible_session", return_value="visible-01"), \
             patch("delegate.Path.is_dir", return_value=True), \
             patch("visible_worker.main", return_value=0) as visible_main:
            exit_code = delegate.launch_visible_mode(args)

        self.assertEqual(exit_code, 0)
        worker_args = visible_main.call_args.args[0]
        task_file_index = worker_args.index("--task-file") + 1
        self.assertEqual(worker_args[task_file_index], str(fake_task.task_path))

    def test_launch_visible_mode_passes_resolved_project_to_worker(self) -> None:
        args = delegate.build_parser().parse_args(
            [
                "--task", "跨项目启动测试",
                "--project", "frontend-demo-visible",
                "--mode", "visible",
                "--no-new-tab",
            ]
        )
        fake_task = Mock()
        fake_task.task_path = Path(".agent/tasks/task-092.md").resolve()
        expected_project = str(Path("frontend-demo-visible").resolve())

        with patch("delegate._read_visible_sessions", return_value=[]), \
             patch("delegate.TaskManager.create_task", return_value=fake_task), \
             patch("delegate._create_visible_ipc_files", return_value=("E:/tmp/result.json", "E:/tmp/status.json", "E:/tmp/command.json")), \
             patch("delegate._create_visible_run_context", return_value=( "run-092", Path(expected_project) / ".agent" / "runs" / "run-092")), \
             patch("delegate._reserve_visible_session", return_value="visible-01"), \
             patch("delegate.Path.is_dir", return_value=True), \
             patch("visible_worker.main", return_value=0) as visible_main:
            exit_code = delegate.launch_visible_mode(args)

        self.assertEqual(exit_code, 0)
        worker_args = visible_main.call_args.args[0]
        project_index = worker_args.index("--project") + 1
        self.assertEqual(worker_args[project_index], expected_project)

    def test_new_untrusted_workspace_tells_worker_to_wait_for_trust(self) -> None:
        args = delegate.build_parser().parse_args(
            ["--task", "普通实现", "--project", "E:/demo/project-new", "--mode", "visible", "--no-new-tab"]
        )
        fake_task = Mock()
        fake_task.task_path = Path("E:/demo/.agent/tasks/task-120.md")
        fake_task.content = "普通实现"
        with patch("delegate._read_visible_sessions", return_value=[]), \
             patch("delegate.TaskManager.create_task", return_value=fake_task), \
             patch("delegate._create_visible_ipc_files", return_value=("E:/tmp/result.json", "E:/tmp/status.json", "E:/tmp/command.json")), \
             patch("delegate._create_visible_run_context", return_value=("run-120", Path("E:/demo/project-new/.agent/runs/run-120"))), \
             patch("delegate._reserve_visible_session", return_value="visible-01"), \
             patch("delegate._workspace_is_trusted", return_value=(False, "未信任")), \
             patch("delegate._configure_claude_auto_permissions", return_value=(True, "configured")), \
             patch("delegate.os.path.isdir", return_value=True), \
             patch("visible_worker.main", return_value=0) as visible_main:
            exit_code = delegate.launch_visible_mode(args)

        self.assertEqual(exit_code, 0)
        worker_args = visible_main.call_args.args[0]
        self.assertIn("--wait-for-workspace-trust", worker_args)
        self.assertEqual(worker_args[worker_args.index("--claude") + 1], "claude --effort medium")

    def test_trusted_workspace_keeps_fixed_startup_injection_path(self) -> None:
        args = delegate.build_parser().parse_args(
            ["--task", "修复 README 拼写", "--project", "E:/demo/project-known", "--mode", "visible", "--no-new-tab"]
        )
        fake_task = Mock()
        fake_task.task_path = Path("E:/demo/.agent/tasks/task-122.md")
        fake_task.content = "修复 README 拼写"
        with patch("delegate._read_visible_sessions", return_value=[]), \
             patch("delegate.TaskManager.create_task", return_value=fake_task), \
             patch("delegate._create_visible_ipc_files", return_value=("E:/tmp/result.json", "E:/tmp/status.json", "E:/tmp/command.json")), \
             patch("delegate._create_visible_run_context", return_value=("run-122", Path("E:/demo/project-known/.agent/runs/run-122"))), \
             patch("delegate._reserve_visible_session", return_value="visible-01"), \
             patch("delegate._workspace_is_trusted", return_value=(True, "已信任")), \
             patch("delegate._configure_claude_auto_permissions", return_value=(True, "configured")), \
             patch("delegate.os.path.isdir", return_value=True), \
             patch("visible_worker.main", return_value=0) as visible_main:
            exit_code = delegate.launch_visible_mode(args)

        self.assertEqual(exit_code, 0)
        worker_args = visible_main.call_args.args[0]
        self.assertNotIn("--wait-for-workspace-trust", worker_args)
        self.assertEqual(worker_args[worker_args.index("--startup-delay") + 1], "8.0")
        self.assertEqual(worker_args[worker_args.index("--claude") + 1], "claude --effort low")

    def test_launch_visible_mode_defaults_to_startup_wait_for_new_tab(self) -> None:
        args = delegate.build_parser().parse_args(
            [
                "--task", "跨项目启动测试",
                "--project", "E:/demo/project-c",
                "--mode", "visible",
            ]
        )
        fake_task = Mock()
        fake_task.task_path = Path("E:/demo/.agent/tasks/task-121.md")

        with patch("delegate._read_visible_sessions", return_value=[]), \
             patch("delegate.TaskManager.create_task", return_value=fake_task), \
             patch("delegate._create_visible_ipc_files", return_value=("E:/tmp/result.json", "E:/tmp/status.json", "E:/tmp/command.json")), \
             patch("delegate._create_visible_run_context", return_value=("run-121", Path("E:/demo/project-c/.agent/runs/run-121"))), \
             patch("delegate._reserve_visible_session", return_value="visible-01"), \
             patch("delegate.shutil.which", return_value="C:/Windows/System32/wt.exe"), \
             patch("delegate.subprocess.Popen"), \
             patch("delegate._wait_for_visible_session_ready", return_value=0) as wait_startup, \
             patch("delegate._wait_for_worker_result") as wait_handoff:
            exit_code = delegate.launch_visible_mode(args)

        self.assertEqual(exit_code, 0)
        wait_startup.assert_called_once_with("E:/tmp/result.json", "E:/tmp/status.json")
        wait_handoff.assert_not_called()

    def test_launch_visible_mode_rejects_new_session_after_reaching_limit(self) -> None:
        args = delegate.build_parser().parse_args(
            [
                "--task", "第 4 个会话",
                "--project", "E:/demo/project-a",
                "--mode", "visible",
            ]
        )
        existing = [
            {"session_id": "visible-01", "state": "Running", "task_id": "201", "task_path": "task-201.md"},
            {"session_id": "visible-02", "state": "Running", "task_id": "202", "task_path": "task-202.md"},
            {"session_id": "visible-03", "state": "WaitingNextInstruction", "task_id": "203", "task_path": "task-203.md"},
        ]

        with patch("delegate._read_visible_sessions", return_value=existing), \
             patch("delegate.TaskManager.create_task"):
            exit_code = delegate.launch_visible_mode(args)

        self.assertEqual(exit_code, 1)


if __name__ == "__main__":
    unittest.main()
