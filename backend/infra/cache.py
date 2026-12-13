import json
import logging
import os
from itertools import batched
from typing import Any

import redis

logger = logging.getLogger(__name__)


class RedisCache:
    def __init__(self):
        self.redis_url = os.getenv("REDIS_URL", "redis://localhost:6379/0")
        self.key_prefix = os.getenv("REDIS_KEY_PREFIX", "supermew")
        self.default_ttl = int(os.getenv("REDIS_CACHE_TTL_SECONDS", "300"))
        self._client = None

    def _get_client(self):
        if self._client is None:
            self._client = redis.Redis.from_url(self.redis_url, decode_responses=True)
        return self._client

    def _key(self, key: str) -> str:
        return f"{self.key_prefix}:{key}"

    def get_many_json(self, keys: list[str]) -> dict[str, Any]:
        """缓存不可用时整批回源，损坏的 JSON 只影响对应键。"""
        if not keys:
            return {}
        try:
            values = self._get_client().mget([self._key(key) for key in keys])
        except (redis.RedisError, OSError, ValueError):
            logger.warning("Redis 批量读取失败，改从数据库读取 %d 个父块", len(keys))
            return {}

        hits = {}
        for key, value in zip(keys, values, strict=True):
            if value:
                try:
                    hits[key] = json.loads(value)
                except ValueError:
                    logger.warning("Redis 缓存内容损坏，将从数据库回源")
        return hits

    def set_many_json(self, values: dict[str, Any], ttl: int | None = None) -> None:
        """分批回填避免大文档占满发送缓冲区，每个键独立过期。"""
        try:
            for batch in batched(values.items(), 256):
                with self._get_client().pipeline(transaction=False) as pipe:
                    for key, value in batch:
                        payload = json.dumps(value, ensure_ascii=False)
                        pipe.setex(self._key(key), ttl or self.default_ttl, payload)
                    pipe.execute()
        except (redis.RedisError, OSError, TypeError, ValueError):
            logger.warning("Redis 批量回填失败，后续请求将从数据库读取")

    def delete(self, key: str) -> None:
        try:
            self._get_client().delete(self._key(key))
        except Exception:
            return

    def delete_strict(self, *keys: str) -> int:
        """版本清理必须先成功失效缓存，连接故障交给调用方重试。"""
        if not keys:
            return 0
        return int(self._get_client().delete(*(self._key(key) for key in keys)))


cache = RedisCache()
