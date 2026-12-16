"""每次教练请求独享一组只读工具、权限范围和文档引用。"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.models.schemas import RetrievalResult
from app.services.practice_service import get_practice_stats
from app.services.question_service import get_questions_by_knowledge
from app.services.retrieval_service import RetrievalService, retrieval_service


class NoArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


class SearchArgs(NoArgs):
    query: str = Field(min_length=1, max_length=256, description="具体的知识点或检索词")


class QuestionArgs(NoArgs):
    category: str | None = Field(None, min_length=1, max_length=100, description="题库分类原名")
    keyword: str | None = Field(None, min_length=1, max_length=100, description="题干中的短关键词")
    difficulty: Literal["easy", "medium", "hard"] | None = None


@dataclass(frozen=True)
class Tool:
    label: str
    description: str
    schema: type[BaseModel]
    run: Callable[..., Awaitable[dict]]

    def definition(self, name: str) -> dict:
        return {
            "type": "function",
            "function": {
                "name": name,
                "description": self.description,
                "parameters": self.schema.model_json_schema(),
            },
        }


class CoachTools:
    def __init__(self, user_id: str, knowledge_id: str, enable_search: bool,
                 *, retriever: RetrievalService | None = None):
        self.user_id = user_id
        self.knowledge_id = knowledge_id
        self._retriever = retriever or retrieval_service
        self.documents: list[RetrievalResult] = []
        self._numbers: dict[str, int] = {}
        self.allowed = {
            "get_practice_stats": Tool(
                "查看练习记录", "仅查询个人表现或基于练习定制建议时使用。含长期掌握情况、错题和最近十次反馈。",
                NoArgs, self._stats,
            ),
        }
        if enable_search:
            self.allowed["search_knowledge"] = Tool(
                "检索知识库", "按知识点查文档和题库资料，文档带本轮引用编号。自动判断资料是否足够并按需补查。",
                SearchArgs, self._search,
            )
            self.allowed["find_questions"] = Tool(
                "从题库选题", "查找最多五道备选练习题。可按分类、难度或关键词筛选，缺省查全部。",
                QuestionArgs, self._questions,
            )

    @property
    def definitions(self) -> list[dict]:
        return [tool.definition(name) for name, tool in self.allowed.items()]

    async def _stats(self) -> dict:
        stats = await get_practice_stats(self.user_id, self.knowledge_id)
        feedback = {row.id: row.feedback[:300] for row in stats.recent_records}
        memory = {}
        for status in ("repeated_errors", "learning", "mastered"):
            items = [row for row in stats.memory if row.status == status]
            memory[status] = {
                "count": len(items),
                "examples": [
                    {"question": row.question[:300], "category": row.category,
                     "attempts": row.attempts, "recent_scores": row.recent_scores}
                    for row in items[:5]
                ],
            }
        return {
            "memory": memory,
            "total": stats.total_count,
            "average_score": stats.average_score if stats.total_count else None,
            "by_category": sorted(stats.by_category, key=lambda row: row["average_score"])[:20],
            "by_difficulty": stats.by_difficulty[:10],
            "recent": [
                {
                    "question": row["question"][:300],
                    "category": row["category"],
                    "score": row["score"],
                    "time": row["evaluated_at"],
                    "feedback": feedback[row["id"]],
                }
                for row in stats.recent
            ],
        }

    async def _questions(self, **filters) -> dict:
        questions = await get_questions_by_knowledge(
            self.knowledge_id, self.user_id, limit=5, **filters
        )
        # 出题时仅提供题干，避免把参考答案提前展示给用户。
        return {"questions": [
            {"question": q.question[:800], "category": q.category, "difficulty": q.difficulty}
            for q in questions
        ]}

    async def _search(self, query: str) -> dict:
        rows = await self._retriever.retrieve(query, self.knowledge_id, self.user_id)
        results = []
        for row in rows:
            if row.metadata.get("type") == "question":
                results.append({"type": "题库知识", "content": row.content[:1200]})
                continue
            # 编号按这一轮内第一次命中的顺序分配，后续搜索可复用同一片段。
            if row.id not in self._numbers:
                self.documents.append(row)
                self._numbers[row.id] = len(self.documents)
            results.append({
                "citation": f"[{self._numbers[row.id]}]",
                "title": row.metadata.get("filename", ""),
                "content": row.content[:1200],
            })
        return {"results": results}
