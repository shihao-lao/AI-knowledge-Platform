"""验证服务端的检索模型选择、结果对齐及异常降级。"""

import json
from unittest.mock import AsyncMock

import httpx
import pytest

from app.core.rag.reranker import Reranker
from app.infrastructure.llm import siliconflow
from app.infrastructure.vectordb.memory_index import MemoryIndex
from app.models.schemas import RetrievalResult
from app.services import retrieval_service as retrieval


@pytest.mark.asyncio
async def test_independent_keys_and_out_of_order_provider_results(monkeypatch):
    local = retrieval.RetrievalService()
    local.model_name = siliconflow.EMBED_MODEL
    monkeypatch.setenv("EMBED_API_KEY", "embed-test")
    monkeypatch.setenv("RERANK_API_KEY", "rerank-test")
    monkeypatch.setenv("OPENAI_API_BASE", "https://other.invalid/v1")
    service = retrieval.RetrievalService()
    assert service._collection("kb") != local._collection("kb")
    docs = [RetrievalResult(id=str(i), content=t) for i, t in enumerate(["CSS", "闭包"])]

    def handle(request):
        body = json.loads(request.content)
        assert request.url.host == "api.siliconflow.cn"
        if request.url.path == "/v1/embeddings":
            assert request.headers["Authorization"] == "Bearer embed-test"
            assert body["input"] == ["CSS", "闭包"]
            assert body["model"] == "BAAI/bge-m3"
            return httpx.Response(200, json={"data": [
                {"index": 1, "embedding": [0, 3]}, {"index": 0, "embedding": [4, 0]},
            ]})
        assert request.url.path == "/v1/rerank"
        assert request.headers["Authorization"] == "Bearer rerank-test"
        assert body["model"] == "BAAI/bge-reranker-v2-m3"
        assert body["query"] == "闭包" and body["documents"] == ["CSS", "闭包"]
        return httpx.Response(200, json={"results": [
            {"index": 1, "relevance_score": 0.93}, {"index": 0, "relevance_score": 0.17},
        ]})

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(
        transport=httpx.MockTransport(handle), **kw
    ))
    assert await service._embed(["CSS", "闭包"]) == [[1, 0], [0, 1]]
    result = await Reranker().rerank("闭包", docs, top_k=1)
    assert [(row.id, row.score, row.source) for row in result] == [("1", 0.93, "rerank")]
    assert docs[1].score == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_vector", [[0, 0], [1], [float("nan"), 0]])
async def test_invalid_vector_never_reaches_milvus(monkeypatch, bad_vector):
    monkeypatch.setenv("EMBED_API_KEY", "test")
    monkeypatch.setattr(siliconflow, "_post", AsyncMock(return_value={"data": [
        {"index": 0, "embedding": [1, 0]}, {"index": 1, "embedding": bad_vector},
    ]}))
    with pytest.raises(ValueError):
        await retrieval.RetrievalService()._embed(["a", "b"])


@pytest.mark.asyncio
@pytest.mark.parametrize("index,score", [(0, 0.95), (2, 0.95), (1, 2.0), (True, 0.95)])
async def test_bad_rerank_response_keeps_rrf_order(monkeypatch, index, score):
    monkeypatch.setenv("RERANK_ENABLED", "1")
    monkeypatch.setenv("RERANK_API_KEY", "test")
    monkeypatch.setattr(retrieval, "reranker", Reranker())
    monkeypatch.setattr(siliconflow, "_post", AsyncMock(return_value={"results": [
        {"index": 0, "relevance_score": 0.1}, {"index": index, "relevance_score": score},
    ]}))
    docs = [RetrievalResult(id=k, content=k) for k in ["a", "b"]]
    result = await retrieval.RetrievalService()._rerank("q", docs, top_k=1)
    assert result == docs[:1]


@pytest.mark.asyncio
async def test_memory_search_follows_current_sql_rows_and_reuses_unchanged_vectors(monkeypatch):
    monkeypatch.setenv("VECTOR_BACKEND", "memory")
    monkeypatch.setenv("RERANK_ENABLED", "0")
    service = retrieval.RetrievalService()
    texts = {"闭包": [1, 0], "样式": [0, 1], "布局": [0, 1], "lexical": [1, 0]}
    embed = AsyncMock(side_effect=lambda batch: [texts[t] for t in batch])
    monkeypatch.setattr(service, "_embed", embed)
    rows = {
        "a": RetrievalResult(id="a", content="闭包"),
        "b": RetrievalResult(id="b", content="样式"),
    }
    monkeypatch.setattr(service, "_corpus", AsyncMock(return_value=rows))
    assert await service.sync_knowledge("kb", "owner")
    assert (await service.retrieve("lexical", "kb", "owner"))[0].id == "a"
    assert [c.args[0] for c in embed.await_args_list] == [["闭包", "样式"], ["lexical"]]
    rows.pop("a")
    rows["b"].content = "布局"
    assert [row.id for row in await service.retrieve("lexical", "kb", "owner")] == ["b"]
    assert embed.await_args_list[-2].args[0] == ["布局"]
    assert await service.sync_knowledge("another", "owner")
    assert embed.await_args_list[-1].args[0] == ["布局"]


@pytest.mark.asyncio
async def test_bounded_memory_index_evicts_without_corrupting_live_queries(monkeypatch):
    index = MemoryIndex(capacity=1)
    embed = AsyncMock(return_value=[[1, 0]])
    rows = {"a": RetrievalResult(id="a", content="闭包")}
    first = await index.prepare("kb", rows, {"a": "digest"}, embed)
    await index.prepare("other", rows, {"a": "digest"}, embed)
    assert await index.search(first, [1, 0], 2) == ["a"]
    await index.prepare("kb", rows, {"a": "digest"}, embed)
    assert embed.await_count == 3
    service = retrieval.RetrievalService()
    service._memory = index
    rows["b"] = RetrievalResult(id="b", content="样式")
    monkeypatch.setattr(service, "_corpus", AsyncMock(return_value=rows))
    monkeypatch.setattr(service, "_embed", embed)
    hits = await service.retrieve("闭包", "kb", "owner")
    assert [row.id for row in hits] == ["a"] and hits[0].source == "keyword"
    assert embed.await_count == 3
