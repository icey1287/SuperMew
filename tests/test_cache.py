import unittest
from unittest.mock import MagicMock, call

from backend.infra.cache import RedisCache


class RedisCacheTests(unittest.TestCase):
    def test_batch_read_isolates_bad_json_and_retains_the_other_hits(self):
        cache = RedisCache()
        cache.key_prefix = "app"
        cache._client = MagicMock()
        cache._client.mget.return_value = [None, "{", '{"text":"内容"}']
        self.assertEqual({"c": {"text": "内容"}}, cache.get_many_json(["a", "b", "c"]))
        cache._client.mget.assert_called_once_with(["app:a", "app:b", "app:c"])

    def test_batch_fill_keeps_prefix_and_per_key_ttl(self):
        cache = RedisCache()
        cache.key_prefix = "app"
        cache.default_ttl = 90
        cache._client = MagicMock()
        pipe = cache._client.pipeline.return_value.__enter__.return_value
        cache.set_many_json({"a": "内容", "b": 10})
        cache._client.pipeline.assert_called_once_with(transaction=False)
        self.assertEqual(
            [call("app:a", 90, '"内容"'), call("app:b", 90, "10")],
            pipe.setex.call_args_list,
        )
        pipe.execute.assert_called_once()
        cache.set_many_json({"c": True}, ttl=12)
        pipe.setex.assert_called_with("app:c", 12, "true")

    def test_batch_redis_outage_allows_database_reads_but_blocks_invalidation(self):
        cache = RedisCache()
        cache._client = MagicMock()
        cache._client.mget.side_effect = ConnectionError()
        cache._client.pipeline.side_effect = ConnectionError()
        cache._client.delete.side_effect = ConnectionError()
        self.assertEqual({}, cache.get_many_json(["a", "b"]))
        cache.set_many_json({"a": 1})
        with self.assertRaises(ConnectionError):
            cache.delete_strict("a", "b")

    def test_strict_delete_propagates_transport_failure(self):
        class BrokenClient:
            def delete(self, _key):
                raise ConnectionError("redis unavailable")

        cache = RedisCache()
        cache._client = BrokenClient()

        with self.assertRaises(ConnectionError):
            cache.delete_strict("parent_chunk:chunk-1")

    def test_best_effort_delete_remains_non_throwing(self):
        class BrokenClient:
            def delete(self, _key):
                raise ConnectionError("redis unavailable")

        cache = RedisCache()
        cache._client = BrokenClient()

        self.assertIsNone(cache.delete("ephemeral"))


if __name__ == "__main__":
    unittest.main()
