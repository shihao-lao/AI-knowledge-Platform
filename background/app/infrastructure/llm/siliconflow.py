"""硅基流动的检索模型。服务端密钥只发往固定的官方地址。"""

import math
import os
from typing import Any

import httpx

BASE_URL = "https://api.siliconflow.cn/v1"
EMBED_MODEL = "BAAI/bge-m3"
RERANK_MODEL = "BAAI/bge-reranker-v2-m3"


async def _post(endpoint: str, key: str, payload: dict[str, Any]) -> dict:
    async with httpx.AsyncClient(timeout=15) as client:
        response = await client.post(
            f"{BASE_URL}/{endpoint}",
            headers={"Authorization": f"Bearer {key}"},
            json=payload,
        )
        response.raise_for_status()
        return response.json()


def _ordered(rows: list[dict], size: int) -> list[dict]:
    """按输入索引恢复顺序，拒绝缺项、重复和越界，避免向量或分数错配。"""
    if len(rows) != size or any(type(row["index"]) is not int for row in rows):
        raise ValueError("检索模型返回的索引格式异常")
    ordered = sorted(rows, key=lambda row: row["index"])
    if any(row["index"] != i for i, row in enumerate(ordered)):
        raise ValueError("检索模型返回的索引不完整")
    return ordered


async def embed(texts: list[str], model: str) -> list[list[float]]:
    result = await _post(
        "embeddings",
        os.environ["EMBED_API_KEY"],
        {"model": model, "input": texts, "encoding_format": "float"},
    )
    vectors = []
    for row in _ordered(result["data"], len(texts)):
        vector = row["embedding"]
        norm = math.hypot(*vector)
        if not norm or not math.isfinite(norm) or (vectors and len(vector) != len(vectors[0])):
            raise ValueError("向量维度或数值异常")
        # 本项目 Milvus 使用 L2 距离，文档和查询都要做单位化。
        vectors.append([value / norm for value in vector])
    return vectors


async def rerank_scores(query: str, documents: list[str], model: str) -> list[float]:
    result = await _post(
        "rerank",
        os.environ["RERANK_API_KEY"],
        {"model": model, "query": query, "documents": documents, "return_documents": False,
         "top_n": len(documents)},
    )
    rows = _ordered(result["results"], len(documents))
    scores = [row["relevance_score"] for row in rows]
    if any(type(score) not in (float, int) or not 0 <= score <= 1 for score in scores):
        raise ValueError("精排相关度异常")
    return scores
