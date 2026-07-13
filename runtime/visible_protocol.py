"""visible_protocol.py

visible mode 下 turn sidecar 的最小协议定义与校验。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

SIDECAR_PHASE_CANDIDATE = "candidate_completed"
SIDECAR_PHASE_COMPLETED = "completed_waiting_review"
VALID_SIDECAR_PHASES = {
    SIDECAR_PHASE_CANDIDATE,
    SIDECAR_PHASE_COMPLETED,
}
VALID_WAITING_FOR = {"review", "user_input"}


def _normalize_written_at(value: object) -> float:
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return 0.0
    try:
        return float(text)
    except Exception:
        pass
    normalized = text.replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(normalized).timestamp()
    except Exception:
        return 0.0


def _normalize_artifacts(value: object) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        return [text] if text else []
    if isinstance(value, (list, tuple)):
        items: list[str] = []
        for item in value:
            text = str(item).strip()
            if text:
                items.append(text)
        return items
    text = str(value).strip()
    return [text] if text else []


def build_turn_sidecar_instruction(
    *,
    sidecar_path: str,
    run_id: str,
    task_id: str,
    turn_index: int,
) -> str:
    return (
        f"此外，请在完成本轮任务后把 {sidecar_path} 覆盖写成 JSON，"
        "至少包含这些字段："
        f"run_id='{run_id}'、task_id='{task_id}'、turn_index={turn_index}、"
        f"phase='{SIDECAR_PHASE_CANDIDATE}'、waiting_for='review'、"
        "summary='本轮完成摘要'、artifacts=['产物路径或关键文件']、written_at=<当前时间戳>。"
    )


def build_turn_sidecar_payload(
    *,
    run_id: str,
    task_id: str,
    task_path: str,
    turn_index: int,
    phase: str,
    waiting_for: str,
    summary: str,
    artifacts: object = None,
    written_at: float | int | None = None,
    marker: str = "",
    source: str = "",
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "run_id": str(run_id).strip(),
        "task_id": str(task_id).strip(),
        "task_path": str(task_path).strip(),
        "turn_index": int(turn_index),
        "phase": str(phase).strip(),
        "waiting_for": str(waiting_for).strip(),
        "summary": str(summary).strip(),
        "artifacts": _normalize_artifacts(artifacts),
        "written_at": float(written_at or 0.0),
    }
    if marker:
        payload["marker"] = str(marker).strip()
    if source:
        payload["source"] = str(source).strip()
    return payload


def validate_turn_sidecar(
    payload: object,
    *,
    expected_run_id: str | None = None,
    expected_task_id: str | None = None,
    expected_turn_index: int | None = None,
    allowed_phases: set[str] | None = None,
    required_waiting_for: str | None = None,
    require_summary: bool = True,
) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        return None

    run_id = str(payload.get("run_id", "")).strip()
    task_id = str(payload.get("task_id", "")).strip()
    task_path = str(payload.get("task_path", "")).strip()
    phase = str(payload.get("phase", "")).strip()
    waiting_for = str(payload.get("waiting_for", "")).strip().lower()
    summary = str(payload.get("summary", "")).strip()
    marker = str(payload.get("marker", "")).strip()
    source = str(payload.get("source", "")).strip()

    try:
        turn_index = int(payload.get("turn_index", 0) or 0)
    except Exception:
        return None
    written_at = _normalize_written_at(payload.get("written_at", 0))

    if not run_id or not task_id or turn_index <= 0:
        return None
    allowed = allowed_phases or VALID_SIDECAR_PHASES
    if phase not in allowed:
        return None
    if required_waiting_for and waiting_for != required_waiting_for:
        return None
    if waiting_for and waiting_for not in VALID_WAITING_FOR:
        return None
    if require_summary and not summary:
        return None
    if written_at <= 0:
        return None
    if expected_run_id and run_id != expected_run_id:
        return None
    if expected_task_id and task_id != expected_task_id:
        return None
    if expected_turn_index and turn_index != expected_turn_index:
        return None

    return {
        "run_id": run_id,
        "task_id": task_id,
        "task_path": task_path,
        "turn_index": turn_index,
        "phase": phase,
        "waiting_for": waiting_for,
        "summary": summary,
        "artifacts": _normalize_artifacts(payload.get("artifacts")),
        "written_at": written_at,
        "marker": marker,
        "source": source,
    }
