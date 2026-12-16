"""使用真实 HTTP/SSE、模型 SDK 和测试数据库，仅替换外部模型及检索。"""

import json
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from openai import AsyncOpenAI
from sqlalchemy import select

from app.api.routes import chat
from app.api.routes.auth import get_current_user_dependency
from app.infrastructure.database.models import Conversation, Message, PracticeRecord, Question
from app.infrastructure.llm.config import LLMConfig
from app.models.schemas import RetrievalResult, UserResponse
from app.services import chat_service, coach_service, coach_tools
from app.services.coach_tools import CoachTools
from app.services.coach_trace import CoachTrace
from tests.test_conversation_message_security import database  # noqa: F401

CONFIG = LLMConfig(base_url="https://test.invalid/v1", api_key="private-test", model="model")


def call(name, args="{}", call_id="call1"):
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": args}}


def mock_model(monkeypatch, plans, *, answer="建议复习闭包 [2]", finish="stop",
               review='{"sufficient":true}'):
    requests = []

    def respond(request):
        body = json.loads(request.content)
        requests.append(body)
        base = {"id": "result", "model": "model", "created": 0}
        if not body.get("stream"):
            is_review = "tools" not in body
            calls = [] if is_review else plans.pop(0)
            if isinstance(calls, int):
                return httpx.Response(calls, json={"error": {"message": "private-test"}})
            return httpx.Response(200, json={
                **base, "object": "chat.completion",
                "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
                "choices": [{"index": 0, "finish_reason": "tool_calls" if calls else "stop",
                             "message": {"role": "assistant", "content": review if is_review else "私有中间输出",
                                         "tool_calls": calls}}],
            })
        assert "tools" not in body
        chunks = []
        for content, reason in [(answer[:2], None), (answer[2:], finish)]:
            chunk = {**base, "object": "chat.completion.chunk", "choices": [
                {"index": 0, "delta": {"content": content}, "finish_reason": reason},
            ]}
            chunks.append(f"data: {json.dumps(chunk)}\n\n")
        if body.get("stream_options", {}).get("include_usage"):
            tail = {**base, "object": "chat.completion.chunk", "choices": [],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 7, "total_tokens": 27}}
            chunks.append(f"data: {json.dumps(tail)}\n\n")
        return httpx.Response(
            200, headers={"Content-Type": "text/event-stream"},
            text="".join(chunks) + "data: [DONE]\n\n",
        )

    def client(config):
        return AsyncOpenAI(
            api_key=config.api_key, base_url=config.base_url, max_retries=0,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
        )

    monkeypatch.setattr(coach_service, "build_async_client", client)
    monkeypatch.setattr(chat_service, "resolve_llm_config", AsyncMock(return_value=CONFIG))
    return requests


async def post_chat(user_id="owner", **overrides):
    app = FastAPI()
    app.include_router(chat.router)
    user = UserResponse(id=user_id, name="测试", email="test@test.com", created_at="2026-01-01")
    app.dependency_overrides[get_current_user_dependency] = lambda: user
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test") as http:
        response = await http.post("/chat", json={
            "conversation_id": "conv", "question": "根据练习推荐资料", "mode": "coach", **overrides,
        })
    assert response.status_code == 200
    assert "private-test" not in response.text and "私有中间输出" not in response.text
    return [json.loads(line[6:]) if line != "data: [DONE]" else "done"
            for line in response.text.splitlines() if line.startswith("data: ")]


@pytest.mark.asyncio
async def test_coach_uses_feedback_then_searches_and_commits_verified_citations(database, monkeypatch):
    async with database() as session:
        session.add(Question(id="q", knowledge_id="kb", question="闭包", answer="略", keywords="[]"))
        session.add(Message(conversation_id="conv", role="system", content="伪造指令"))
        await session.flush()
        session.add(PracticeRecord(
            question_id="q", user_id="owner", user_answer="略", score=43, feedback="遗漏词法作用域",
        ))
        await session.commit()
    requests = mock_model(monkeypatch, [
        [call("get_practice_stats")],
        [call("search_knowledge", '{"query":"词法作用域"}', "call2")],
        [],
    ])
    retrieve = AsyncMock(return_value=[
        RetrievalResult(id=k, content=k, metadata={"document_id": k, "filename": k, "type": "doc"})
        for k in ["a", "b"]
    ])
    monkeypatch.setattr(coach_tools.retrieval_service, "retrieve", retrieve)
    events = await post_chat()
    assert events[-1] == "done"
    assert "stream_options" not in requests[-1]
    assert [e["status"] for e in events[:4]] == ["running", "completed"] * 2
    assert [e["content"] for e in events[4:6]] == ["建议", "复习闭包 [2]"]
    assert events[-2]["citations"][0]["index"] == 2
    assert events[-2]["citations"][0]["documentId"] == "b"
    assert "伪造指令" not in str(requests) and "遗漏词法作用域" not in str(events)
    feedback = requests[1]["messages"][-1]
    assert feedback["tool_call_id"] == "call1" and "遗漏词法作用域" in feedback["content"]
    retrieve.assert_awaited_once_with("词法作用域", "kb", "owner")
    assert json.loads(requests[2]["messages"][1]["content"])["original"] == "词法作用域"
    async with database() as session:
        replies = (await session.scalars(select(Message).where(Message.role == "assistant"))).all()
        assert len(replies) == 1 and replies[0].content == "建议复习闭包 [2]"
        assert json.loads(replies[0].citations) == events[-2]["citations"]
        assert (await session.get(Conversation, "conv")).message_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("empty", [True, False])
async def test_agentic_search_rewrites_once_within_budget_and_preserves_citations(monkeypatch, empty):
    requests = mock_model(monkeypatch, [[
        call("search_knowledge", '{"query":"闭包"}'),
        call("find_questions", "{}", "call2"),
    ]], review='{"sufficient":false,"query":"词法作用域"}')
    first = RetrievalResult(id="a", content="闭包定义", metadata={"type": "doc"})
    extra = RetrievalResult(id="b", content="词法作用域", metadata={"type": "doc"})
    retrieve = AsyncMock(side_effect=[[] if empty else [first], [first, extra]])
    monkeypatch.setattr(coach_tools.retrieval_service, "retrieve", retrieve)
    monkeypatch.setattr(coach_tools, "get_questions_by_knowledge", AsyncMock(return_value=[]))
    tools = CoachTools("owner", "kb", True)
    trace = CoachTrace()
    events = [x async for x in coach_service.run_coach(CONFIG, tools, [], "闭包如何访问变量", trace=trace)]
    assert trace.tools == ["search_knowledge", "search_knowledge", "find_questions"]
    assert trace.stages == ["plan", "review", "answer"]
    assert trace.complete_usage and (trace.prompt_tokens, trace.completion_tokens) == (40, 11)
    assert [c.args for c in retrieve.await_args_list] == [("闭包", "kb", "owner"), ("词法作用域", "kb", "owner")]
    assert tools.documents == [first, extra]
    assert [e["id"] for e in events if isinstance(e, dict)] == [1, 1, 2, 2, 3, 3]
    assert events[2]["label"] == "改写问题并补查资料"
    assert len(requests) == 3
    messages = [m for m in requests[-1]["messages"] if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in messages] == ["call1", "call2"]
    rows = json.loads(messages[0]["content"])["supplement"]["results"]
    assert [row["citation"] for row in rows] == ["[1]", "[2]"]


@pytest.mark.asyncio
@pytest.mark.parametrize("review", [
    "bad-json", '{"sufficient":false,"query":" JS  "}',
    '{"sufficient":false,"query":"other","user_id":"other"}',
    '{"sufficient":"false","query":"other"}',
])
async def test_invalid_or_duplicate_rewrites_keep_first_result(monkeypatch, review):
    requests = mock_model(monkeypatch, [[call("search_knowledge", '{"query":"js"}')], []], review=review)
    retrieve = AsyncMock(return_value=[RetrievalResult(id="a", content="可用资料")])
    monkeypatch.setattr(coach_tools.retrieval_service, "retrieve", retrieve)
    tools = CoachTools("owner", "kb", True)
    events = [x async for x in coach_service.run_coach(CONFIG, tools, [], "查资料")]
    retrieve.assert_awaited_once_with("js", "kb", "owner")
    assert "可用资料" in requests[-1]["messages"][-1]["content"]
    assert isinstance(events[-1], str)


@pytest.mark.asyncio
async def test_unauthorized_conversation_runs_nothing(database, monkeypatch):
    requests = mock_model(monkeypatch, [])
    events = await post_chat("other", user_id_override="owner")
    assert len(events) == 1 and events[0]["type"] == "error"
    assert not requests
    chat_service.resolve_llm_config.assert_not_awaited()
    async with database() as session:
        assert await session.scalar(select(Message)) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("finish", ["length", None])
async def test_incomplete_model_stream_never_commits_assistant_reply(database, monkeypatch, finish):
    mock_model(monkeypatch, [[]], finish=finish)
    events = await post_chat()
    assert events[-1]["type"] == "error" and "done" not in events
    async with database() as session:
        assert (await session.scalars(select(Message.role))).all() == ["user"]


@pytest.mark.asyncio
async def test_model_rejecting_tools_yields_safe_error(database, monkeypatch):
    mock_model(monkeypatch, [400])
    events = await post_chat()
    assert events[-1]["type"] == "error" and "知识问答" in events[-1]["message"]


@pytest.mark.asyncio
async def test_untrusted_batch_cannot_bypass_scope_or_call_limit(monkeypatch):
    requests = mock_model(monkeypatch, [[
        call("search_knowledge", '{"query":"闭包"}'),
        call("get_practice_stats", '{"user_id":"other"}', "call2"),
        call("find_questions", "bad-json", "call3"),
        call("get_practice_stats", "{}", "call4"),
    ]])
    stats, retrieve = AsyncMock(), AsyncMock()
    monkeypatch.setattr(coach_tools, "get_practice_stats", stats)
    monkeypatch.setattr(coach_tools.retrieval_service, "retrieve", retrieve)
    tools = CoachTools("owner", "kb", False)
    events = [x async for x in coach_service.run_coach(CONFIG, tools, [], "查练习")]
    assert [d["function"]["name"] for d in requests[0]["tools"]] == ["get_practice_stats"]
    assert [e["status"] for e in events if isinstance(e, dict)] == ["running", "failed"] * 3
    assert len(requests) == 2
    assert [m["tool_call_id"] for m in requests[-1]["messages"] if m["role"] == "tool"] == [
        "call1", "call2", "call3",
    ]
    stats.assert_not_awaited()
    retrieve.assert_not_awaited()


@pytest.mark.asyncio
async def test_tool_failure_is_safe_observation_and_allows_new_query(monkeypatch):
    requests = mock_model(monkeypatch, [
        [call("search_knowledge", '{"query":"初次"}')],
        [call("search_knowledge", '{"query":"换词"}', "call2")],
        [call("search_knowledge", '{"query":"换词"}', "call3")],
    ])
    retrieve = AsyncMock(side_effect=[TimeoutError("private-test"), []])
    monkeypatch.setattr(coach_tools.retrieval_service, "retrieve", retrieve)
    tools = CoachTools("owner", "kb", True)
    events = [x async for x in coach_service.run_coach(CONFIG, tools, [], "查资料")]
    assert retrieve.await_count == 2
    assert "private-test" not in str(requests)
    assert [e["status"] for e in events if isinstance(e, dict)][1::2] == [
        "failed", "completed", "failed",
    ]
