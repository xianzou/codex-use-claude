import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import delegate
import visible_worker
from logger import Logger
from task_manager import TaskInfo


class VisibleCompletionSidecarTests(unittest.TestCase):
    def test_initial_prompt_includes_sidecar_write_instruction(self) -> None:
        task = TaskInfo(
            task_id="010",
            task_path=Path("E:/demo/.agent/tasks/task-010.md"),
            content="do work",
        )

        prompt = task.build_prompt(
            "E:/demo/.agent/runs/run-001/turn-001.status.json",
            run_id="run-001",
            turn_index=1,
        )

        self.assertIn("turn-001.status.json", prompt)
        self.assertIn("candidate_completed", prompt)
        self.assertIn("run_id='run-001'", prompt)
        self.assertIn("turn_index=1", prompt)
        self.assertIn("waiting_for='review'", prompt)
        self.assertIn("artifacts", prompt)
        self.assertIn("此轮任务已完成，等待验收。", prompt)
        self.assertIn("从指定文件和符号开始", prompt)
        self.assertIn("不要为了建立上下文而进行无关的全仓扫描", prompt)
        self.assertIn("说明扩展原因和新增范围", prompt)

    def test_followup_prompt_includes_sidecar_write_instruction(self) -> None:
        task = TaskInfo(
            task_id="011",
            task_path=Path("E:/demo/.agent/tasks/task-011.md"),
            content="fix work",
        )

        prompt = task.build_followup_prompt(
            "E:/demo/.agent/runs/run-001/turn-002.status.json",
            run_id="run-001",
            turn_index=2,
        )

        self.assertIn("turn-002.status.json", prompt)
        self.assertIn("candidate_completed", prompt)
        self.assertIn("run_id='run-001'", prompt)
        self.assertIn("turn_index=2", prompt)
        self.assertIn("此轮任务已完成，等待验收。", prompt)
        self.assertIn("优先遵守任务正文给出的阅读范围", prompt)
        self.assertIn("不要重新进行无关的全仓扫描", prompt)
        self.assertIn("说明扩展原因和新增范围", prompt)

    def test_wait_for_worker_result_prefers_turn_sidecar_completion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            logger = Logger()
            result_file = str(Path(tmp) / "result.json")
            status_file = str(Path(tmp) / "status.json")
            turn_status = Path(tmp) / "turn-001.status.json"
            turn_status.write_text(
                json.dumps(
                    {
                        "run_id": "run-001",
                        "phase": "completed_waiting_review",
                        "task_id": "012",
                        "turn_index": 1,
                        "waiting_for": "review",
                        "summary": "已完成登录页修复",
                        "artifacts": ["frontend-demo-login.html"],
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
                    "task_id": "012",
                    "task_path": "E:/demo/.agent/tasks/task-012.md",
                    "active_task_id": "012",
                    "active_task_path": "E:/demo/.agent/tasks/task-012.md",
                    "active_turn_index": 1,
                    "run_id": "run-001",
                    "active_turn_status_file": str(turn_status),
                    "state": "Running",
                    "phase": "Running",
                    "heartbeat_at": time.time(),
                },
            )

            with patch("delegate._pid_is_alive", return_value=True):
                exit_code = delegate._wait_for_worker_result(result_file, status_file)

            self.assertEqual(exit_code, 0)

    def test_wait_for_worker_result_does_not_accept_candidate_sidecar(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            logger = Logger()
            result_file = str(Path(tmp) / "result.json")
            status_file = str(Path(tmp) / "status.json")
            turn_status = Path(tmp) / "turn-001.status.json"
            turn_status.write_text(
                json.dumps(
                    {
                        "run_id": "run-099",
                        "phase": "candidate_completed",
                        "task_id": "099",
                        "turn_index": 1,
                        "waiting_for": "review",
                        "summary": "候选完成态",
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
                    "task_id": "099",
                    "task_path": "E:/demo/.agent/tasks/task-099.md",
                    "active_task_id": "099",
                    "active_task_path": "E:/demo/.agent/tasks/task-099.md",
                    "active_turn_index": 1,
                    "run_id": "run-099",
                    "active_turn_status_file": str(turn_status),
                    "state": "Running",
                    "phase": "Running",
                    "heartbeat_at": time.time(),
                },
            )
            logger.write_result(
                result_file,
                {
                    "exit_code": 0,
                    "task_id": "099",
                    "task_path": "E:/demo/.agent/tasks/task-099.md",
                    "duration": 1.0,
                    "state": "Exit",
                    "summary": "done",
                },
            )

            with patch("delegate._pid_is_alive", return_value=True):
                exit_code = delegate._wait_for_worker_result(result_file, status_file)

            self.assertEqual(exit_code, 0)
            self.assertFalse(Path(result_file).exists())

    def test_review_completion_requires_promoted_sidecar(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            logger = Logger()
            result_file = str(Path(tmp) / "result.json")
            status_file = str(Path(tmp) / "status.json")
            turn_status = Path(tmp) / "turn-001.status.json"
            turn_status.write_text(
                json.dumps(
                    {
                        "run_id": "run-120",
                        "phase": "candidate_completed",
                        "task_id": "120",
                        "turn_index": 1,
                        "waiting_for": "review",
                        "summary": "真实完成后先写候选 sidecar",
                        "artifacts": ["delegate.py"],
                        "written_at": "2026-07-10T15:44:26.991+08:00",
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            logger.write_result(
                status_file,
                {
                    "pid": 12345,
                    "task_id": "120",
                    "task_path": "E:/demo/.agent/tasks/task-120.md",
                    "active_task_id": "120",
                    "active_task_path": "E:/demo/.agent/tasks/task-120.md",
                    "active_turn_index": 1,
                    "run_id": "run-120",
                    "active_turn_status_file": str(turn_status),
                    "state": "Running",
                    "phase": "Running",
                    "heartbeat_at": time.time(),
                },
            )

            status = logger.read_result(status_file)
            self.assertIsNotNone(status)
            self.assertFalse(delegate._review_completion_ready(status))

            turn_status.write_text(
                json.dumps(
                    {
                        "run_id": "run-120",
                        "phase": "completed_waiting_review",
                        "task_id": "120",
                        "turn_index": 1,
                        "waiting_for": "review",
                        "summary": "真实完成后已提升为等待验收",
                        "artifacts": ["delegate.py"],
                        "written_at": "2026-07-10T15:44:26.991+08:00",
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            self.assertTrue(delegate._review_completion_ready(status))

    def test_manual_confirm_marks_current_visible_turn_complete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            logger = Logger()
            project_dir = str(Path(tmp, "project"))
            Path(project_dir).mkdir(parents=True, exist_ok=True)
            status_file = str(Path(tmp) / "status.json")
            command_file = str(Path(tmp) / "command.json")
            turn_status = Path(tmp) / "turn-003.status.json"
            logger.write_result(
                status_file,
                {
                    "pid": 12345,
                    "project_dir": project_dir,
                    "task_id": "013",
                    "task_path": "E:/demo/.agent/tasks/task-013.md",
                    "active_task_id": "013",
                    "active_task_path": "E:/demo/.agent/tasks/task-013.md",
                    "active_turn_index": 3,
                    "run_id": "run-013",
                    "active_turn_status_file": str(turn_status),
                    "state": "Running",
                    "phase": "Running",
                    "heartbeat_at": time.time(),
                },
            )
            lock_file = delegate._visible_lock_file(project_dir)
            logger.write_result(
                lock_file,
                {
                    "project_dir": project_dir,
                    "status_file": status_file,
                    "command_file": command_file,
                    "task_path": "E:/demo/.agent/tasks/task-013.md",
                    "run_id": "run-013",
                    "created_at": time.time(),
                },
            )

            with patch("delegate._pid_is_alive", return_value=True):
                ok, message = delegate._manually_confirm_visible_completion(project_dir)

            self.assertTrue(ok)
            self.assertIn("已将当前 visible 会话标记为等待验收", message)
            payload = json.loads(turn_status.read_text(encoding="utf-8"))
            self.assertEqual(payload["phase"], "completed_waiting_review")
            self.assertEqual(payload["run_id"], "run-013")
            self.assertEqual(payload["waiting_for"], "review")
            self.assertIn("等待验收", payload["summary"])
            updated_status = logger.read_result(status_file)
            self.assertEqual(updated_status["state"], "WaitingNextInstruction")

    def test_wait_for_worker_result_rejects_mismatched_turn_sidecar(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            logger = Logger()
            result_file = str(Path(tmp) / "result.json")
            status_file = str(Path(tmp) / "status.json")
            turn_status = Path(tmp) / "turn-001.status.json"
            turn_status.write_text(
                json.dumps(
                    {
                        "run_id": "run-777",
                        "phase": "completed_waiting_review",
                        "task_id": "777",
                        "turn_index": 2,
                        "waiting_for": "review",
                        "summary": "错误轮次 sidecar",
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
                    "task_id": "777",
                    "task_path": "E:/demo/.agent/tasks/task-777.md",
                    "active_task_id": "777",
                    "active_task_path": "E:/demo/.agent/tasks/task-777.md",
                    "active_turn_index": 1,
                    "run_id": "run-777",
                    "active_turn_status_file": str(turn_status),
                    "state": "Running",
                    "phase": "Running",
                    "heartbeat_at": time.time(),
                },
            )
            logger.write_result(
                result_file,
                {
                    "exit_code": 0,
                    "task_id": "777",
                    "task_path": "E:/demo/.agent/tasks/task-777.md",
                    "duration": 1.0,
                    "state": "Exit",
                    "summary": "fallback result",
                },
            )

            with patch("delegate._pid_is_alive", return_value=True):
                exit_code = delegate._wait_for_worker_result(result_file, status_file)

            self.assertEqual(exit_code, 0)

    def test_visible_worker_promotes_valid_candidate_sidecar(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sidecar_path = Path(tmp) / "turn-001.status.json"
            sidecar_path.write_text(
                json.dumps(
                    {
                        "run_id": "run-123",
                        "task_id": "015",
                        "task_path": "E:/demo/.agent/tasks/task-015.md",
                        "turn_index": 1,
                        "phase": "candidate_completed",
                        "waiting_for": "review",
                        "summary": "已完成 sidecar 校验增强",
                        "artifacts": ["delegate.py", "visible_worker.py"],
                        "written_at": time.time(),
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            payload = visible_worker._write_turn_completion_sidecar(
                {
                    "run_id": "run-123",
                    "task_id": "015",
                    "task_path": "E:/demo/.agent/tasks/task-015.md",
                    "active_task_id": "015",
                    "active_task_path": "E:/demo/.agent/tasks/task-015.md",
                    "active_turn_index": 1,
                    "active_turn_status_file": str(sidecar_path),
                }
            )

            self.assertIsNotNone(payload)
            self.assertEqual(payload["phase"], "completed_waiting_review")
            self.assertEqual(payload["summary"], "已完成 sidecar 校验增强")
            self.assertEqual(payload["artifacts"], ["delegate.py", "visible_worker.py"])


if __name__ == "__main__":
    unittest.main()
