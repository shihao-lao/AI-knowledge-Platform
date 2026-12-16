"""离线验证评测口径，真实调用通过 scripts.evaluate_coach 单独发起。"""

from unittest.mock import AsyncMock

import pytest

from app.models.schemas import RetrievalResult
from app.services.coach_trace import CoachTrace
from scripts import evaluate_coach as benchmark
from tests.test_coach_agent import CONFIG, mock_model, call


def test_metrics_preserve_failures_and_exclude_non_retrieval_cases():
    case = benchmark.Case("citation", "资料", ("search_knowledge",), ("答案",), "goal")
    trace = CoachTrace(tools=["search_knowledge"], stages=["plan", "answer"], usage_count=2,
                       prompt_tokens=100, completion_tokens=50)
    docs = [RetrievalResult(id=key, content="资料", metadata={"document_id": key})
            for key in ("other", "goal")]
    hit = benchmark.grade(case, trace, docs, "答案 [2]", 100, None)
    wrong = benchmark.grade(case, trace, docs, "答案 [1]", 200, None)
    assert wrong["retrieval_hit"] and not wrong["completed"]
    assert wrong["failed_checks"] == ["cited_target"]
    assert benchmark.grade(case, trace, docs, "略 [2]", 100, None)["failed_checks"] == ["required_terms"]
    assert not benchmark.grade(case, trace, docs, "答案 [2] [3]", 100, None)["completed"]
    missing = benchmark.grade(case, CoachTrace(), [], "", 900, "TimeoutError")
    no_tool = benchmark.grade(benchmark.Case("noop", "问候", (), ("你好",)),
                              CoachTrace(stages=["plan", "answer"]), [], "你好", 300, None)
    summary = benchmark.summarize([hit, wrong, missing, no_tool], (2, 8))
    assert summary["retrieval_cases"] == 3
    assert summary["retrieval_hit_rate"] == 0.6667
    assert summary["tool_accuracy"] == 0.75
    assert summary["task_completion_rate"] == 0.5
    assert summary["p95_ms"] == 900 and summary["mean_ms"] == 375
    assert summary["reported_tokens"] == 300
    assert not summary["usage_complete"] and summary["estimated_llm_cost_cny"] is None
    assert benchmark.summarize([hit], (2, 8))["estimated_llm_cost_cny"] == 0.0006
    assert benchmark.summarize([hit])["estimated_llm_cost_cny"] is None
    assert benchmark.summarize([no_tool])["retrieval_hit_rate"] is None


@pytest.mark.asyncio
async def test_evaluation_runs_real_loop_with_sample_data_and_no_database(monkeypatch):
    case = next(c for c in benchmark.CASES if c.name == "combine")
    mock_model(monkeypatch, [
        [call("get_practice_stats")],
        [call("search_knowledge", '{"query":"闭包"}', "second")],
        [],
    ], answer="闭包复习卡 JS-314 [1]")
    retriever = benchmark.SampleRetrieval()
    data = await retriever._corpus("sample", "sample")
    monkeypatch.setattr(retriever, "retrieve", AsyncMock(return_value=[data["closure"]]))
    row = await benchmark.evaluate(case, CONFIG, retriever)
    assert row["completed"] and row["tools_correct"] and row["retrieval_hit"]
    assert row["stages"] == ["plan", "plan", "review", "plan", "answer"]
    assert row["usage_complete"] and (row["prompt_tokens"], row["completion_tokens"]) == (60, 15)
    assert "JS-314" not in str(row)


@pytest.mark.asyncio
async def test_failed_benchmark_is_counted_without_exposing_exception(monkeypatch):
    mock_model(monkeypatch, [400])
    row = await benchmark.evaluate(benchmark.CASES[-1], CONFIG, benchmark.SampleRetrieval())
    assert row["error"] == "CoachError" and "private-test" not in str(row)
    assert not row["tools_correct"] and not row["completed"] and not row["usage_complete"]
