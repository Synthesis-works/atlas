"""Regression: run_benchmark must accept dataset_id passed as dataset_version_id.

Agents sometimes confuse the dataset id (create_dataset "id") with the dataset
version id (create_dataset "version_id"). The tool should resolve the dataset id
to its latest version instead of inserting a bad FK and poisoning the session.
"""

import uuid
from types import SimpleNamespace

from apps.backend.agent.tools.execution_tools import RunBenchmarkTool
from tests.backend.test_agent_tool_scope import _seed_benchmark, _seed_dataset, _seed_project


def test_run_benchmark_resolves_dataset_id_to_latest_version(db_session, monkeypatch):
    project = _seed_project(db_session, uuid.uuid4())
    _bm, bv = _seed_benchmark(db_session, project.id)
    ds, dv = _seed_dataset(db_session, project.id)

    captured = {}

    class FakeService:
        def __init__(self, *a, **k):
            pass

        def submit_execution(self, **kwargs):
            captured.update(kwargs)
            return SimpleNamespace(id=uuid.uuid4())

    monkeypatch.setattr(
        "packages.execution_engine.application.execution_app_service.ExecutionApplicationService",
        FakeService,
    )
    monkeypatch.setattr(
        "packages.llm.registry.ModelRegistry.get_all_models",
        staticmethod(lambda: [{"model": "mock", "provider": "mock", "available": True}]),
    )
    monkeypatch.setattr("apps.backend.worker.wake_client.notify_worker_wake", lambda: None)

    tool = RunBenchmarkTool()
    result = tool.execute(
        db_session,
        benchmark_version_id=str(bv.id),
        dataset_version_id=str(ds.id),  # dataset id, NOT version id
        target_models=["mock"],
        project_id=str(project.id),
        user_id=str(uuid.uuid4()),
    )

    assert result["status"] == "DISPATCHED"
    assert captured["dataset_version_id"] == dv.id
    assert captured["benchmark_version_id"] == bv.id
