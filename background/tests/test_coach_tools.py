"""教练工具复用业务查询，并限制到本次对话的用户和知识库。"""

from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from app.infrastructure.database.models import Knowledge, PracticeRecord, Question, _utcnow
from app.models.schemas import RetrievalResult
from app.services.coach_tools import CoachTools
from app.services.retrieval_service import retrieval_service
from tests.test_conversation_message_security import database  # noqa: F401


@pytest.mark.asyncio
async def test_stats_and_questions_scoped_and_do_not_reveal_answers(database):
    async with database() as session:
        session.add(Knowledge(id="kb2", user_id="owner", name="另一知识库"))
        await session.flush()
        session.add_all([
            Question(id="q", knowledge_id="kb", category="React", question="解释闭包",
                     answer="参考答案", keywords="[]"),
            Question(id="other", knowledge_id="kb2", category="React", question="他库内容",
                     answer="他库答案", keywords="[]"),
            Question(id="old", knowledge_id="kb", category="React", question="已删除",
                     answer="已删除答案", keywords="[]", deleted_at=_utcnow()),
        ])
        await session.flush()
        for user_id, question_id, score in [("owner", "q", 45), ("other", "q", 60),
                                            ("owner", "other", 90)]:
            session.add(PracticeRecord(
                question_id=question_id, user_id=user_id, user_answer="私人答案",
                score=score, feedback=f"反馈{score}",
            ))
        await session.commit()

    tools = CoachTools("owner", "kb", True)
    stats = await tools.allowed["get_practice_stats"].run()
    assert stats["total"] == 1 and stats["average_score"] == 45
    assert stats["recent"][0]["feedback"] == "反馈45"
    assert "私人答案" not in str(stats)
    questions = await tools.allowed["find_questions"].run(category="React")
    assert questions == {"questions": [
        {"question": "解释闭包", "category": "React", "difficulty": "medium"}
    ]}
    with pytest.raises(ValueError, match="知识库不存在"):
        await CoachTools("other", "kb", True).allowed["get_practice_stats"].run()


def test_tool_args_cannot_change_request_scope_or_reenable_search():
    tools = CoachTools("owner", "kb", False)
    assert list(tools.allowed) == ["get_practice_stats"]
    assert [t["function"]["name"] for t in tools.definitions] == ["get_practice_stats"]
    for tool in CoachTools("owner", "kb", True).allowed.values():
        with pytest.raises(ValidationError):
            tool.schema.model_validate_json('{"user_id":"other","knowledge_id":"kb2"}')
    with pytest.raises(ValidationError):
        CoachTools("owner", "kb", True).allowed["search_knowledge"].schema.model_validate_json(
            '{"query":"   "}'
        )


@pytest.mark.asyncio
async def test_document_numbers_are_per_request_and_survive_follow_up_searches(monkeypatch):
    doc_a = RetrievalResult(id="a", content="A", metadata={"type": "doc"})
    doc_b = RetrievalResult(id="b", content="B", metadata={"type": "doc"})
    question = RetrievalResult(id="q", content="Q", metadata={"type": "question"})
    retrieve = AsyncMock(side_effect=[[question, doc_a], [doc_b, doc_a], [doc_b]])
    monkeypatch.setattr(retrieval_service, "retrieve", retrieve)
    tools = CoachTools("owner", "kb", True)
    search = tools.allowed["search_knowledge"].run
    first = (await search(query="初次"))["results"]
    assert "citation" not in first[0] and first[1]["citation"] == "[1]"
    second = (await search(query="补查"))["results"]
    assert [r["citation"] for r in second] == ["[2]", "[1]"]
    assert tools.documents == [doc_a, doc_b]
    fresh = CoachTools("owner", "kb", True)
    assert (await fresh.allowed["search_knowledge"].run(query="下轮"))["results"][0]["citation"] == "[1]"
    retrieve.assert_awaited_with("下轮", "kb", "owner")
