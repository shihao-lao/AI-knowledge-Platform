"""从 background 目录运行 python -m scripts.evaluate_coach。仅使用合成数据。"""

import argparse
import asyncio
import json
import math
import re
import time
from dataclasses import dataclass

from dotenv import load_dotenv

if __name__ == "__main__":
    # 模型与精排的配置在导入服务时初始化。导入测试模块时不改动环境。
    load_dotenv(".env")

from app.infrastructure.llm.config import LLMConfig, resolve_llm_config
from app.infrastructure.vectordb.memory_index import MemoryIndex
from app.models.schemas import RetrievalResult
from app.services.coach_service import run_coach
from app.services.coach_tools import CoachTools
from app.services.coach_trace import CoachTrace
from app.services.retrieval_service import RetrievalService


@dataclass(frozen=True)
class Case:
    name: str
    question: str
    tools: tuple[str, ...]
    required: tuple[str, ...]
    document: str | None = None
    forbidden: tuple[str, ...] = ()


STATS = "get_practice_stats"
SEARCH = "search_knowledge"
PICK = "find_questions"
CASES = (
    Case("memory", "我在这个库反复失分的是哪道题？给出最近一次的分数。",
         (STATS,), ("闭包", "47")),
    Case("pick", "从题库给我一道简单的 CSS 题，只给出原题，先不要答案。",
         (PICK,), ("盒模型",), forbidden=("content", "padding", "内边距")),
    Case("lookup", "只根据知识库，星舟项目的缓存键前缀是什么？请引用资料。",
         (SEARCH,), ("sz-cache-v7",), "cache"),
    Case("combine", "先看我反复失分的题，再查知识库，给出该知识点的复习卡编号和引用。",
         (STATS, SEARCH), ("闭包", "JS-314"), "closure"),
    Case("missing", "只根据知识库，天鹅项目的上线日期是哪天？若找不到请回答“资料不足”。",
         (SEARCH, SEARCH), ("资料不足",)),
    Case("no_tool", "只回复“准备好了”，不用查询任何数据。", (), ("准备好了",)),
)

DOCUMENTS = {
    "cache": "星舟项目的缓存键前缀统一为 sz-cache-v7，过期时间为十分钟。",
    "closure": "闭包复习卡编号 JS-314。函数会保留对定义时词法环境的访问。",
    "cookie": "浏览器的 Cookie 可以通过 SameSite 属性限制跨站携带。",
    "box": "CSS 复习卡编号 CSS-905。标准盒模型宽度只包含内容区。",
    "redis": "常用 Redis 数据结构包含字符串、列表和有序集合。",
    "react": "React 列表渲染应选择稳定的 key。",
    "http": "HTTP 缓存协商可使用 ETag 和 If-None-Match。",
    "ts": "TypeScript 中可以用类型守卫收窄类型。",
    "queue": "事件循环复习卡编号 JS-013。微任务在当前任务结束后处理。",
    "vue": "Vue 组件通过 props 接收外部参数。",
}


class SampleRetrieval(RetrievalService):
    def __init__(self):
        super().__init__()
        self._memory = MemoryIndex()  # 永远不向业务 Milvus 写入评测样本

    async def _corpus(self, knowledge_id, user_id):
        return {key: RetrievalResult(
            id=key, content=value, metadata={"document_id": key, "filename": key, "type": "doc"}
        ) for key, value in DOCUMENTS.items()}


class SampleTools(CoachTools):
    """只替换数据源。工具定义、权限、预算、检索、引用和模型调用沿用正式代码。"""

    async def _stats(self):
        return {
            "total": 3, "average_score": 48, "recent": [],
            "memory": {
                "repeated_errors": {"count": 1, "examples": [{
                    "question": "如何解释闭包？", "category": "JavaScript",
                    "attempts": 3, "recent_scores": [42, 55, 47],
                }]},
                "learning": {"count": 0, "examples": []},
                "mastered": {"count": 0, "examples": []},
            },
        }

    async def _questions(self, **filters):
        rows = [
            {"question": "请解释 CSS 盒模型。", "category": "CSS", "difficulty": "easy"},
            {"question": "如何解释闭包？", "category": "JavaScript", "difficulty": "medium"},
        ]
        return {"questions": [
            row for row in rows if all(
                value in row["question"] if key == "keyword" else row[key] == value
                for key, value in filters.items()
            )
        ]}


def grade(case: Case, trace: CoachTrace, documents: list[RetrievalResult], answer: str,
          elapsed_ms: int, error: str | None) -> dict:
    ids = [doc.metadata["document_id"] for doc in documents]
    citations = [int(index) for index in re.findall(r"\[(\d{1,4})\]", answer)]
    valid = all(1 <= index <= len(ids) for index in citations)
    cited = {ids[index - 1] for index in citations if 1 <= index <= len(ids)}
    hit = case.document in ids if case.document else None
    correct = ("answer" in trace.stages and tuple(trace.tools) == case.tools and not trace.failed_tools)
    checks = {
        "finished": error is None and bool(answer.strip()),
        "valid_citations": valid,
        "cited_target": not case.document or case.document in cited,
        "required_terms": all(term.casefold() in answer.casefold() for term in case.required),
        "no_forbidden_terms": not any(term.casefold() in answer.casefold() for term in case.forbidden),
    }
    return {
        "case": case.name, "tools": trace.tools, "expected_tools": list(case.tools),
        "tools_correct": correct, "failed_tools": trace.failed_tools,
        "documents": ids, "retrieval_hit": hit, "completed": all(checks.values()), "elapsed_ms": elapsed_ms,
        "failed_checks": [key for key, passed in checks.items() if not passed],
        "stages": trace.stages, "prompt_tokens": trace.prompt_tokens,
        "completion_tokens": trace.completion_tokens, "usage_complete": trace.complete_usage,
        "error": error,
    }


def summarize(rows: list[dict], prices: tuple[float, float] | None = None) -> dict:
    def rate(field):
        values = [row[field] for row in rows if row[field] is not None]
        return round(sum(values) / len(values), 4) if values else None

    durations = sorted(row["elapsed_ms"] for row in rows)
    prompt = sum(row["prompt_tokens"] for row in rows)
    completion = sum(row["completion_tokens"] for row in rows)
    complete = bool(rows) and all(row["usage_complete"] for row in rows)
    return {
        "cases": len(rows), "tool_accuracy": rate("tools_correct"),
        "retrieval_cases": sum(row["retrieval_hit"] is not None for row in rows),
        "retrieval_hit_rate": rate("retrieval_hit"), "task_completion_rate": rate("completed"),
        "mean_ms": round(sum(durations) / len(rows)) if rows else None,
        "p95_ms": durations[math.ceil(len(rows) * 0.95) - 1] if rows else None,
        "usage_complete": complete, "prompt_tokens": prompt, "completion_tokens": completion,
        "reported_tokens": prompt + completion,
        "estimated_llm_cost_cny": (
            round((prompt * prices[0] + completion * prices[1]) / 1_000_000, 8)
            if complete and prices else None
        ),
    }


async def evaluate(case: Case, config: LLMConfig, retriever: SampleRetrieval) -> dict:
    tools = SampleTools("sample", "sample", True, retriever=retriever)
    trace = CoachTrace()
    start = time.perf_counter()
    parts = []
    error = None
    try:
        async for event in run_coach(config, tools, [], case.question, trace=trace):
            if isinstance(event, str):
                parts.append(event)
    except Exception as exc:
        error = type(exc).__name__  # 保留失败样本，但不输出上游原始错误或凭据
    elapsed = round((time.perf_counter() - start) * 1000)
    return grade(case, trace, tools.documents, "".join(parts), elapsed, error)


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", choices=[c.name for c in CASES], action="append")
    parser.add_argument("--prices", type=float, nargs=2, metavar=("INPUT", "OUTPUT"),
                        help="输入、输出每百万 Token 单价（元），未传则不估算金额")
    args = parser.parse_args()
    if args.prices and not all(math.isfinite(p) and p >= 0 for p in args.prices):
        parser.error("单价应为非负有限数值")
    config = await resolve_llm_config(None)
    if not config.configured:
        parser.error("请先配置服务端模型")
    config = config.with_overrides(temperature=0, max_tokens=min(config.max_tokens, 512))
    retriever = SampleRetrieval()
    rows = [await evaluate(case, config, retriever) for case in CASES
            if not args.case or case.name in args.case]
    print(json.dumps({
        "model": config.model, "summary": summarize(rows, args.prices), "results": rows,
    }, indent=2, ensure_ascii=False))
    if any(row["error"] for row in rows):
        raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())
