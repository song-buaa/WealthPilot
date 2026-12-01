import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from backend.agents.contracts import ExecutionOutput, PlanningOutput
from backend.agents.expressing_agent import ExpressingAgent
from backend.api import knowledge
from backend.services import research_service
from backend.services.investment_policy import runtime
from decision_engine import llm_engine
from decision_engine.data_loader import InvestmentRules, LoadedData, UserProfile


@pytest.mark.parametrize(
    "mode,query,expected",
    [
        ("POLICY_ACTIVE", "什么是再平衡", ""),
        ("POLICY_ACTIVE", "什么是投资纪律", ""),
        ("UNAVAILABLE", "什么是再平衡", ""),
        ("POLICY_ACTIVE", "我的投资政策如何看待再平衡", "VERIFIED_POLICY_REF"),
        ("LEGACY", "我的配置目标是什么", "无生效"),
        ("UNAVAILABLE", "我的投资纪律是什么", "暂不可读"),
    ],
)
def test_general_uses_policy_only_for_personal_questions(monkeypatch, mode, query, expected):
    def current(portfolio_id):
        assert expected
        return SimpleNamespace(mode=mode)

    def prompt(portfolio_id, **kwargs):
        assert expected and mode != "UNAVAILABLE"
        return "\nVERIFIED_POLICY_REF" if mode == "POLICY_ACTIVE" else ""

    seen = []
    monkeypatch.setattr(runtime, "current", current)
    monkeypatch.setattr(runtime, "prompt", prompt)
    monkeypatch.setattr(llm_engine, "chat", lambda question, history: seen.append(question) or "解释")

    async def answer():
        plan = PlanningOutput(route="general", intent={"primary_intent": "Education"})
        old = SimpleNamespace(retrieved_principles=[SimpleNamespace(content="LEGACY_SENTINEL")])
        return [chunk async for chunk in ExpressingAgent().run_streaming(
            plan, ExecutionOutput(loaded_data=old), query
        )]

    assert asyncio.run(answer())
    assert len(seen) == 1
    assert seen[0] == query if not expected else expected in seen[0]
    assert "LEGACY_SENTINEL" not in seen[0]


def test_no_active_policy_strips_injected_legacy_limits(monkeypatch):
    for key in runtime.POLICY_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    data = LoadedData(
        profile=UserProfile(), positions=[], target_position=None,
        rules=InvestmentRules(.4, .8, .2, 1.35),
        full_discipline_rules={"old": "LEGACY_SENTINEL"},
        retrieved_principles=["LEGACY_SENTINEL"],
    )
    loaded = runtime.sanitize_loaded(data, 1)
    assert loaded.policy_context["status"] == "NOT_ACTIVE"
    assert loaded.rules_provenance == {"status": "NOT_ACTIVE"}
    assert loaded.full_discipline_rules == {}
    assert not loaded.retrieved_principles
    assert loaded.rules.min_cash_pct == "NOT_APPLICABLE_USE_POLICY_REFERENCE"
    assert llm_engine._build_allocation_payload("配置", loaded)["computed_plan"] is None
    from backend.graph.tools import execute_calc_deviation, execute_propose_increment
    assert not execute_calc_deviation().by_class
    assert not execute_propose_increment(increment_amount=100).plan_items


def test_research_original_and_existing_reference_preserve_path_without_index(tmp_path, monkeypatch):
    monkeypatch.setattr(research_service, "__file__", str(tmp_path / "backend/services/research_service.py"))
    monkeypatch.setattr(research_service, "_KNOWLEDGE_BASE_ROOT", tmp_path / "knowledge_base")
    monkeypatch.setattr(knowledge, "_KNOWLEDGE_ROOT", tmp_path / "knowledge_base")
    research_file = research_service._persist_to_knowledge_base(
        "已归档的研究原文", {"object_name": "Apple"}, "historical report"
    )
    # The producer normally returns a path relative to the repository root.
    assert research_file
    file_path = Path(research_service.__file__).resolve().parents[2] / research_file
    historical_path = "knowledge_base/" + file_path.relative_to(knowledge._KNOWLEDGE_ROOT).as_posix()
    resolved = asyncio.run(knowledge.get_knowledge_file(historical_path))
    assert resolved["content"] == "已归档的研究原文"
    assert not (knowledge._KNOWLEDGE_ROOT / "_index").exists()

    sibling = tmp_path / "knowledge_base_private"
    sibling.mkdir()
    (sibling / "private.md").write_text("private")
    (knowledge._KNOWLEDGE_ROOT / "escaped.md").symlink_to(sibling / "private.md")
    for path in ("escaped.md", "../knowledge_base_private/private.md"):
        with pytest.raises(HTTPException) as denied:
            asyncio.run(knowledge.get_knowledge_file(path))
        assert denied.value.status_code == 403
