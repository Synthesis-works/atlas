import os
import re
import time
import uuid
from typing import Any, Dict, List
from sqlalchemy.orm import Session

from atlas_db.models.execution import Execution, ExecutionStatus
from apps.backend.agent.state import AgentPermission
from apps.backend.agent.tools.base import BaseTool
from packages.llm.clients.gemini import GeminiClient
from packages.llm.clients.grok import GrokClient
from packages.llm.clients.mistral import MistralClient
from packages.llm.models.prompt import Prompt

# Centralized model registry holds available target configurations
_benchmark_execution_store: dict[str, dict[str, Any]] = {}

# Terminal execution statuses (must match ExecutionStatus values).
TERMINAL_EXECUTION_STATUSES = {"COMPLETED", "FAILED", "CANCELLED", "TIMED_OUT"}

# Backoff schedule for the blocking wait tool: immediate check first, then
# exponential-ish delays capped at 30s. GHA queue+run windows observed in
# production span ~40-120s; this covers them with <=8 polls.
WAIT_POLL_SCHEDULE_S: tuple[float, ...] = (2, 4, 8, 15, 30, 30)

# Injectable sleep so tests can simulate long waits instantly.
_sleep = time.sleep


def get_configured_models() -> dict[str, Any]:
    """Inspects environment keys to return available vs unavailable LLM models."""
    from packages.llm.registry import ModelRegistry

    all_models = ModelRegistry.get_all_models()
    available = [m for m in all_models if m["available"]]
    unavailable = [m for m in all_models if not m["available"]]
    return {
        "available_models": available,
        "unavailable_models": unavailable,
    }


class GetAvailableModelsTool(BaseTool):
    name = "get_available_models"
    description = (
        "Check which LLM models are currently available and configured with valid API credentials."
    )
    required_permission = AgentPermission.READ
    parameters_schema = {
        "type": "object",
        "properties": {},
    }

    def execute(self, db: Session, **kwargs: Any) -> Any:

        return get_configured_models()


def _normalize_answer(raw_text: str, expected: str) -> str:
    """Extracts concise normalized answer from raw LLM text response."""
    text = raw_text.strip()
    if not text:
        return ""

    exp_clean = expected.strip().lower()

    # Check if expected appears cleanly in response
    if exp_clean and exp_clean in text.lower():
        return expected.strip()

    # Extract numbers if expected is numeric
    if exp_clean.isdigit():
        numbers = re.findall(r"\b\d+\b", text)
        if numbers:
            return str(numbers[0])

    # Clean markdown formatting and return first meaningful non-empty line
    lines = [
        line.strip()
        for line in text.split("\n")
        if line.strip() and not line.strip().startswith("**")
    ]
    if lines:
        return lines[0][:120]
    return text[:120]


class RunBenchmarkTool(BaseTool):
    name = "run_benchmark"
    description = "Dispatch execution run(s) for a benchmark against one or more target LLM models."
    required_permission = AgentPermission.EXECUTE
    parameters_schema = {
        "type": "object",
        "properties": {
            "benchmark_version_id": {
                "type": "string",
                "description": "UUID of the benchmark version to run.",
            },
            "dataset_version_id": {
                "type": "string",
                "description": "UUID of the dataset VERSION to run (the version_id returned by create_dataset). Do NOT pass the dataset_id.",
            },
            "target_models": {
                "type": "array",
                "description": "List of model identifiers to test (e.g. ['gemini-3.1-flash-lite', 'grok-2-latest']).",
            },
        },
        "required": ["benchmark_version_id", "dataset_version_id", "target_models"],
    }

    def execute(self, db: Session, **kwargs: Any) -> Any:
        benchmark_version_id = kwargs.get("benchmark_version_id")
        if benchmark_version_id is None:
            raise ValueError("benchmark_version_id is required")
        # Accept dataset_id as a fallback alias; models sometimes confuse the two.
        dataset_version_id = kwargs.get("dataset_version_id") or kwargs.get("dataset_id")
        if dataset_version_id is None:
            raise ValueError("dataset_version_id is required")
        target_models = kwargs.get("target_models")
        if target_models is None:
            raise ValueError("target_models is required")
        try:
            bv_uuid = uuid.UUID(str(benchmark_version_id))
            dv_uuid = uuid.UUID(str(dataset_version_id))
        except ValueError:
            raise ValueError("Invalid benchmark_version_id or dataset_version_id UUID")

        # A version without an evaluation strategy can never be evaluated;
        # refuse to dispatch rather than produce another dead run.
        from atlas_db.models.authoring import BenchmarkVersion as DBBenchmarkVersion

        benchmark_version = (
            db.query(DBBenchmarkVersion).filter(DBBenchmarkVersion.id == bv_uuid).first()
        )
        if not benchmark_version:
            raise ValueError(f"Benchmark version '{benchmark_version_id}' not found")
        if not benchmark_version.evaluation_strategy_id:
            raise ValueError(
                f"Benchmark version '{benchmark_version_id}' has no evaluation strategy "
                "attached and cannot be run. Recreate it via create_benchmark with a "
                "supported evaluation_method."
            )

        # Validate/resolve dataset_version_id. Agents sometimes pass the dataset_id
        # (create_dataset returns both "id" and "version_id"); resolve that to the
        # latest dataset version instead of failing with a DB FK violation that
        # poisons the session.
        from atlas_db.models.dataset import Dataset as DBDataset, DatasetVersion as DBDatasetVersion

        dataset_version = db.query(DBDatasetVersion).filter(DBDatasetVersion.id == dv_uuid).first()
        if not dataset_version:
            dataset = db.query(DBDataset).filter(DBDataset.id == dv_uuid).first()
            if dataset:
                dataset_version = (
                    db.query(DBDatasetVersion)
                    .filter(DBDatasetVersion.dataset_id == dataset.id)
                    .order_by(DBDatasetVersion.created_at.desc())
                    .first()
                )
                if not dataset_version:
                    raise ValueError(
                        f"Dataset '{dataset_version_id}' exists but has no versions. "
                        "Create a dataset version first."
                    )
                dv_uuid = dataset_version.id
            else:
                raise ValueError(
                    f"Dataset version '{dataset_version_id}' not found. "
                    "Pass dataset_version_id as the version_id returned by create_dataset "
                    "(not the dataset id)."
                )

        proj_id = kwargs.get("project_id")
        if not proj_id:
            from atlas_db.models.authoring import Benchmark as DBBenchmark

            anchor = (
                db.query(DBBenchmark)
                .filter(DBBenchmark.id == benchmark_version.benchmark_id)
                .first()
            )
            if anchor and anchor.project_id:
                proj_id = anchor.project_id
        if not proj_id:
            raise ValueError(
                "No project is available for this task. Create a project first (use create_project) "
                "or provide project_id."
            )
        agent_task_id = kwargs.get("task_id")
        user_id = kwargs.get("user_id") or uuid.UUID("00000000-0000-0000-0000-000000000003")

        # Validate that selected models are configured/available in our registry
        from packages.llm.registry import ModelRegistry

        all_models = ModelRegistry.get_all_models()
        available_model_names = {m["model"] for m in all_models if m["available"]}
        available_identifiers = {
            f"{m['provider']}/{m['model']}" for m in all_models if m["available"]
        }

        dispatchable: list[str] = []
        skipped_models: list[dict[str, str]] = []
        for model in target_models:
            if model not in available_model_names and model not in available_identifiers:
                skipped_models.append({"model": model, "reason": "not configured/available"})
            else:
                dispatchable.append(model)
        if not dispatchable:
            available = [m["model"] for m in all_models if m.get("available")]
            raise ValueError(
                "None of the requested models are configured/available: "
                + ", ".join(s["model"] for s in skipped_models)
                + f". Available models: {available[:10]}"
            )

        # Instantiate core ExecutionApplicationService
        from packages.execution_engine.application.execution_app_service import (
            ExecutionApplicationService,
        )
        from packages.execution_engine.domain.services import ExecutionService
        from packages.execution_engine.persistence.repository import SqlAlchemyExecutionRepository
        from atlas_db.repositories.authoring import BenchmarkRepository

        domain_service = ExecutionService()
        execution_repo = SqlAlchemyExecutionRepository(db)
        benchmark_repo = BenchmarkRepository(db)
        service = ExecutionApplicationService(domain_service, execution_repo, benchmark_repo)

        created_ids = []
        for model in dispatchable:
            execution = service.submit_execution(
                benchmark_version_id=bv_uuid,
                dataset_version_id=dv_uuid,
                submitted_by=user_id,
                target_model=model,
            )
            created_ids.append(str(execution.id))

        # Commit transaction so worker or synchronous eager task can query the records
        try:
            db.commit()
        except Exception as e:
            db.rollback()
            raise ValueError(f"Database error: {e}")
            raise

        # Post-commit, fire-and-forget: nudge the Render worker so it wakes and
        # drains the outbox row committed above. Submission never fails on this.
        from apps.backend.worker.wake_client import notify_worker_wake

        notify_worker_wake()

        # Update AgentTask with execution tracking
        if agent_task_id:
            from apps.backend.routers.agent import _agent_tasks_db

            try:
                task_obj = _agent_tasks_db.get(uuid.UUID(agent_task_id))
                if task_obj:
                    if not hasattr(task_obj, "execution_ids") or not task_obj.execution_ids:
                        task_obj.execution_ids = []
                    for eid in created_ids:
                        if eid not in task_obj.execution_ids:
                            task_obj.execution_ids.append(eid)
            except Exception:
                pass

        result = {
            "benchmark_version_id": benchmark_version_id,
            "execution_ids": created_ids,
            "models_dispatched": dispatchable,
            "status": "DISPATCHED",
            "message": (
                f"Successfully submitted {len(dispatchable)} asynchronous execution(s). "
                "They run remotely and are NOT immediately complete. Call wait_for_runs with "
                "these execution_ids: it blocks until every run reaches a terminal state "
                "(COMPLETED, FAILED, CANCELLED, TIMED_OUT) or the wall-clock deadline, then "
                "returns the final statuses. Only call evaluate_run for executions whose "
                "final status is COMPLETED."
            ),
        }
        if skipped_models:
            result["skipped_models"] = skipped_models
            result["message"] += (
                " Skipped unavailable models: "
                + ", ".join(s["model"] for s in skipped_models)
                + "."
            )
        return result


class GetRunStatusTool(BaseTool):
    name = "get_run_status"
    description = "Check status, progress, and output summary of a queued or running execution."
    required_permission = AgentPermission.READ
    parameters_schema = {
        "type": "object",
        "properties": {
            "execution_id": {"type": "string", "description": "UUID of execution to inspect."},
        },
        "required": ["execution_id"],
    }

    def execute(self, db: Session, **kwargs: Any) -> Any:
        execution_id = kwargs.get("execution_id")
        if execution_id is None:
            raise ValueError("execution_id is required")

        try:
            exec_uuid = uuid.UUID(execution_id)
        except ValueError:
            return {
                "execution_id": execution_id,
                "status": "FAILED",
                "error": f"Invalid UUID: '{execution_id}'",
                "progress": "0%",
            }

        from atlas_db.models.execution import Execution as DBExecution

        exec_obj = db.query(DBExecution).filter(DBExecution.id == exec_uuid).first()
        if not exec_obj:
            from packages.execution_engine.persistence.models import ExecutionModel

            exec_obj = db.query(ExecutionModel).filter(ExecutionModel.id == exec_uuid).first()

        if not exec_obj:
            return {
                "execution_id": execution_id,
                "status": "FAILED",
                "error": f"Execution {execution_id} not found in database.",
                "progress": "0%",
            }

        # Normalize status string from enum or raw text
        status_val = str(exec_obj.status).split(".")[-1]
        total = getattr(exec_obj, "total_items", 0) or 0
        completed = getattr(exec_obj, "completed_items", 0) or 0
        progress_pct = f"{int((completed / total) * 100)}%" if total > 0 else "0%"

        return {
            "execution_id": execution_id,
            "status": status_val,
            "progress": progress_pct,
            "completed_items": completed,
            "total_items": total,
        }


def _fetch_execution_status(db: Session, exec_uuid: uuid.UUID) -> dict[str, Any]:
    """Single-execution status snapshot shared by get_run_status/wait_for_runs."""
    from atlas_db.models.execution import Execution as DBExecution

    exec_obj = db.query(DBExecution).filter(DBExecution.id == exec_uuid).first()
    if not exec_obj:
        from packages.execution_engine.persistence.models import ExecutionModel

        exec_obj = db.query(ExecutionModel).filter(ExecutionModel.id == exec_uuid).first()
    if not exec_obj:
        # Execution not yet visible in DB (e.g., transaction not committed).
        # Return QUEUED as the expected initial status for a newly dispatched
        # execution, avoiding the confusing "UNKNOWN" state in the UI.
        return {"execution_id": str(exec_uuid), "status": "QUEUED"}

    status_val = str(exec_obj.status).split(".")[-1]
    total = getattr(exec_obj, "total_items", 0) or 0
    completed = getattr(exec_obj, "completed_items", 0) or 0
    progress_pct = f"{int((completed / total) * 100)}%" if total > 0 else "0%"
    return {
        "execution_id": str(exec_uuid),
        "status": status_val,
        "progress": progress_pct,
        "completed_items": completed,
        "total_items": total,
    }


class WaitForRunsTool(BaseTool):
    name = "wait_for_runs"
    description = (
        "Block until one or more asynchronous executions reach a terminal state "
        "(COMPLETED, FAILED, CANCELLED, TIMED_OUT), polling on a bounded backoff "
        "schedule. Returns final statuses for every execution. This is the ONLY "
        "sanctioned way to wait for remote runs; do not busy-poll get_run_status."
    )
    required_permission = AgentPermission.READ
    parameters_schema = {
        "type": "object",
        "properties": {
            "execution_ids": {
                "type": "array",
                "description": (
                    "UUIDs of the executions to wait for. Defaults to all executions "
                    "dispatched by this task."
                ),
                "items": {"type": "string"},
            },
            "timeout_seconds": {
                "type": "number",
                "description": (
                    "Optional wall-clock deadline in seconds. Defaults to the platform "
                    "execution-wait deadline."
                ),
            },
        },
    }

    def execute(self, db: Session, **kwargs: Any) -> Any:
        from apps.backend.config import settings

        raw_ids = kwargs.get("execution_ids")
        if raw_ids is None and kwargs.get("task_id"):
            from apps.backend.routers.agent import _agent_tasks_db

            try:
                agent_task = _agent_tasks_db.get(uuid.UUID(str(kwargs["task_id"])))
                if agent_task:
                    raw_ids = list(agent_task.execution_ids)
            except Exception:
                raw_ids = None
        if not raw_ids:
            raise ValueError("execution_ids is required (or dispatch runs via run_benchmark first)")

        parsed: list[uuid.UUID] = []
        for eid in raw_ids:
            try:
                parsed.append(uuid.UUID(str(eid)))
            except ValueError:
                raise ValueError(f"Invalid execution UUID: '{eid}'")

        max_deadline = float(settings.agent_execution_wait_deadline_seconds)
        requested = kwargs.get("timeout_seconds")
        deadline_s = (
            min(float(requested), 2 * max_deadline) if requested is not None else max_deadline
        )

        started = time.monotonic()
        schedule_idx = 0
        snapshots: dict[str, dict[str, Any]] = {}
        while True:
            snapshots = {str(eid): _fetch_execution_status(db, eid) for eid in parsed}
            states = {s.get("status", "UNKNOWN") for s in snapshots.values()}

            if states <= TERMINAL_EXECUTION_STATUSES:
                all_completed = states == {"COMPLETED"}
                return {
                    "status": "COMPLETED" if all_completed else "EXECUTION_FAILED",
                    "waited_seconds": round(time.monotonic() - started, 1),
                    "executions": snapshots,
                    "message": (
                        "All executions reached a terminal state."
                        if all_completed
                        else "Some executions finished with a non-COMPLETED terminal state."
                    ),
                }

            elapsed = time.monotonic() - started
            if elapsed >= deadline_s:
                pending = [
                    s["execution_id"]
                    for s in snapshots.values()
                    if s.get("status") not in TERMINAL_EXECUTION_STATUSES
                ]
                return {
                    "status": "WAIT_TIMEOUT",
                    "waited_seconds": round(elapsed, 1),
                    "executions": snapshots,
                    "non_terminal_execution_ids": pending,
                    "message": (
                        f"Wait deadline of {deadline_s:.0f}s exceeded; executions still in "
                        "flight: "
                        + ", ".join(f"{eid}={snapshots[eid].get('status')}" for eid in pending)
                    ),
                }

            delay = WAIT_POLL_SCHEDULE_S[min(schedule_idx, len(WAIT_POLL_SCHEDULE_S) - 1)]
            schedule_idx += 1
            _sleep(delay)
