"""小型本地知识库用的有界向量缓存，检索范围始终由本次 SQL 查询决定。"""

import asyncio
import heapq
import math
from array import array
from collections import OrderedDict
from collections.abc import Awaitable, Callable

from app.models.schemas import RetrievalResult


class MemoryIndex:
    def __init__(self, capacity: int = 2048):
        self.capacity = capacity
        self._cache: OrderedDict[tuple[str, str], array] = OrderedDict()

    async def prepare(
        self,
        collection: str,
        records: dict[str, RetrievalResult],
        hashes: dict[str, str],
        embed: Callable[[list[str]], Awaitable[list[list[float]]]],
    ) -> dict[str, array]:
        if len(records) > self.capacity:
            raise ValueError("知识库超过本地向量索引容量，请使用 Milvus")

        # 一次查询持有自己的向量快照，别的知识库淘汰缓存时不会影响本轮检索。
        vectors = {}
        missing = {}
        for key, digest in hashes.items():
            cache_key = (collection, digest)
            if cache_key in self._cache:
                self._cache.move_to_end(cache_key)
                vectors[digest] = self._cache[cache_key]
            else:
                missing[digest] = records[key].content

        pending = list(missing)
        for offset in range(0, len(pending), 32):
            batch = pending[offset:offset + 32]
            values = await embed([missing[digest] for digest in batch])
            for digest, value in zip(batch, values, strict=True):
                vectors[digest] = array("f", value)
                self._cache[(collection, digest)] = vectors[digest]
                if len(self._cache) > self.capacity:
                    self._cache.popitem(last=False)
        return {key: vectors[digest] for key, digest in hashes.items()}

    @staticmethod
    async def search(vectors: dict[str, array], query: list[float], limit: int) -> list[str]:
        return await asyncio.to_thread(
            heapq.nsmallest, limit, vectors, key=lambda key: math.dist(query, vectors[key])
        )
