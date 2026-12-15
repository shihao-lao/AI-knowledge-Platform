# -*- coding: utf-8 -*-
"""知识问答与复习教练共用会话鉴权、历史、引用、消息持久化和 SSE。"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from contextlib import aclosing

from fastapi.responses import StreamingResponse
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.output_parsers import StrOutputParser
from langchain_core.prompts import ChatPromptTemplate, MessagesPlaceholder
from loguru import logger
from sqlalchemy import select, update

from app.infrastructure.database.models import Conversation, Knowledge, Message
from app.infrastructure.database.session import get_session_context
from app.infrastructure.llm.config import (
    NOT_CONFIGURED_HINT,
    LLMConfig,
    build_chat_model,
    resolve_llm_config,
)
from app.models.schemas import RetrievalResult
from app.services.coach_service import CoachError, run_coach
from app.services.coach_tools import CoachTools
from app.services.retrieval_service import retrieval_service


QA_SYSTEM_PROMPT = """你是一位严谨的 AI 知识助手。请根据以下检索到的参考资料回答用户问题。

要求：
1. 仅根据提供的参考资料作答，若资料不足请明确说明
2. 回答中引用来源时使用 [1]、[2] 等形式，与参考资料编号一致
3. 回答要准确、简洁、有条理
4. 如果参考资料中没有相关内容，不要编造

参考资料：
{context}"""

# ==================== 对话历史管理 ====================


def _get_chat_history(
    session_messages: list[Message], max_turns: int = 10
) -> list:
    """从数据库消息构建 LangChain 消息列表（滑动窗口）。"""
    history = []
    # 系统指令只由服务端 Prompt 提供，旧客户端写入的 system 消息不能进入历史。
    dialogue = [msg for msg in session_messages if msg.role in {"user", "assistant"}]
    recent = dialogue[-max_turns * 2 :]

    for msg in recent:
        if msg.role == "user":
            history.append(HumanMessage(content=msg.content))
        elif msg.role == "assistant":
            history.append(AIMessage(content=msg.content))

    return history


def _build_context_block(results: list[RetrievalResult]) -> str:
    """将检索结果格式化为参考资料文本块。"""
    if not results:
        return "（无检索到相关资料）"

    lines = []
    for i, r in enumerate(results, start=1):
        lines.append(f"[{i}] {r.content}")
    return "\n\n".join(lines)


async def _stream_question(
    config: LLMConfig, history: list[Message], question: str, contexts: list[RetrievalResult]
) -> AsyncIterator[str]:
    prompt = ChatPromptTemplate.from_messages([
        ("system", QA_SYSTEM_PROMPT),
        MessagesPlaceholder(variable_name="chat_history"),
        ("human", "{question}"),
    ])
    chain = prompt | build_chat_model(config, streaming=True) | StrOutputParser()
    async for chunk in chain.astream({
        "context": _build_context_block(contexts),
        "chat_history": _get_chat_history(history),
        "question": question,
    }):
        yield chunk


class ChatService:
    """认证后的每次请求只访问当前会话所属知识库。"""

    async def handle_chat(
        self,
        conversation_id: str,
        question: str,
        user_id: str,
        enable_search: bool = True,
        mode: str = "question",
    ) -> StreamingResponse:
        """处理聊天请求，返回 SSE 流式响应。"""
        if mode not in {"question", "coach"}:
            raise ValueError("模拟面试由 interview_service 管理，请使用面试接口")

        async def event_generator():
            try:
                async with get_session_context() as session:
                    knowledge_id = await session.scalar(
                        select(Knowledge.id).join(Conversation).where(
                            Conversation.id == conversation_id, Knowledge.user_id == user_id
                        )
                    )
                    if not knowledge_id:
                        yield self._sse_error("对话不存在")
                        return
                    recent = await session.scalars(
                        select(Message).where(
                            Message.conversation_id == conversation_id,
                            Message.role.in_(["user", "assistant"]),
                        )
                        .order_by(Message.created_at.desc())
                        .limit(20)
                    )
                    db_messages = list(reversed(recent.all()))

                llm_config = await resolve_llm_config(user_id)
                if not llm_config.configured:
                    yield self._sse_error(NOT_CONFIGURED_HINT)
                    return

                await self._save_message(conversation_id, "user", question)
                if mode == "coach":
                    tools = CoachTools(user_id, knowledge_id, enable_search)
                    history = [{"role": m.role, "content": m.content} for m in db_messages]
                    stream = run_coach(llm_config, tools, history, question)
                    contexts = tools.documents
                else:
                    contexts = []
                    if enable_search:
                        contexts = await retrieval_service.retrieve(question, knowledge_id, user_id)
                    stream = _stream_question(llm_config, db_messages, question, contexts)

                chunks = []
                async with aclosing(stream):
                    async for part in stream:
                        if isinstance(part, dict):
                            yield self._sse(part)
                        else:
                            chunks.append(part)
                            yield self._sse({"type": "delta", "content": part})

                full_answer = "".join(chunks)
                if not full_answer.strip():
                    yield self._sse_error("模型没有返回有效回答，请重试。")
                    return
                citations = self._extract_citations(full_answer, contexts)
                await self._save_message(
                    conversation_id,
                    "assistant",
                    full_answer,
                    citations=citations,
                )

                if citations:
                    yield self._sse({"type": "citations", "citations": citations})

                yield self._sse_done()

            except CoachError as exc:
                yield self._sse_error(str(exc))
            except TimeoutError:
                yield self._sse_error("本次请求超时，请重试。")
            except Exception as exc:
                logger.error("聊天处理失败: {}", type(exc).__name__)
                yield self._sse_error("聊天处理失败，请检查模型配置或稍后重试。")

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    # ── 引用提取 ──

    def _extract_citations(
        self, answer: str, contexts: list[RetrievalResult]
    ) -> list[dict]:
        """从回答中解析 [n] 引用并映射到检索结果。"""
        import re

        refs = [int(x) for x in re.findall(r"\[(\d{1,4})\]", answer)]
        citations = []
        seen: set[int] = set()
        for idx in refs:
            if idx in seen or idx < 1 or idx > len(contexts):
                continue
            seen.add(idx)
            r = contexts[idx - 1]
            if r.metadata.get("type") == "question":
                continue
            citations.append(
                {
                    "index": idx,
                    "documentId": r.metadata.get("document_id", r.id),
                    "documentTitle": r.metadata.get("filename", ""),
                    "chunkIndex": r.metadata.get("chunk_index", 0),
                    "preview": r.content[:200],
                    "confidenceScore": r.score,
                }
            )
        return citations

    # ── 数据库操作 ──

    async def _save_message(
        self,
        conversation_id: str,
        role: str,
        content: str,
        citations: list[dict] | None = None,
    ) -> None:
        """保存消息到数据库。"""
        async with get_session_context() as session:
            msg = Message(
                id=str(uuid.uuid4()),
                conversation_id=conversation_id,
                role=role,
                content=content,
                citations=json.dumps(citations or [], ensure_ascii=False),
            )
            session.add(msg)

            await session.execute(
                update(Conversation)
                .where(Conversation.id == conversation_id)
                .values(message_count=Conversation.message_count + 1)
            )
            await session.commit()

    # ── SSE 事件格式 ──

    @staticmethod
    def _sse(event: dict) -> bytes:
        return f"data: {json.dumps(event, ensure_ascii=False)}\n\n".encode()

    @staticmethod
    def _sse_error(error: str) -> bytes:
        return f"data: {json.dumps({'type': 'error', 'message': error}, ensure_ascii=False)}\n\n".encode()

    @staticmethod
    def _sse_done() -> bytes:
        return b"data: [DONE]\n\n"


# 全局实例
chat_service = ChatService()
