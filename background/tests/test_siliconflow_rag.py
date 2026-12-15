"""验证服务端的检索模型选择、结果对齐及异常降级。"""

import json
from unittest.mock import AsyncMock

import httpx
import pytest

from app.core.rag.reranker import Reranker
from app.infrastructure.llm import siliconflow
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
