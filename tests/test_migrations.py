import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.schema import CreateSchema, DropSchema

from backend.db.models import Run, Thread, User
from backend.events.journal import RunEventJournal
from backend.infra.database import alembic_config


def test_retiring_offline_evaluation_preserves_shared_grader(tmp_path):
    url = f"sqlite:///{tmp_path / 'existing.db'}"
    config = alembic_config(url)
    command.upgrade(config, "0019_structured_output_method")
    engine = create_engine(url)
    with engine.begin() as db:
        db.execute(
            text("""
            INSERT INTO model_profiles
                (id, display_name, provider, model_name, base_url, timeout_seconds,
                 supports_stream, supports_structured_output, enabled, source, version, created_at, updated_at)
            VALUES ('profile', '共享模型', 'openai', 'model', '', 30, 1, 1, 1, 'user', 1,
                    CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
        """)
        )
        db.execute(
            text("""
            INSERT INTO model_assignments(role, profile_id, updated_at)
            VALUES ('grader','profile',CURRENT_TIMESTAMP), ('evaluator','profile',CURRENT_TIMESTAMP)
        """)
        )
    command.upgrade(config, "head")
    with engine.connect() as db:
        assert db.execute(
            text("SELECT role, profile_id FROM model_assignments")
        ).all() == [("grader", "profile")]
        assert db.scalar(text("SELECT display_name FROM model_profiles")) == "共享模型"
    engine.dispose()


def test_sandbox_retirement_preserves_custom_skills_and_other_tools(tmp_path):
    url = f"sqlite:///{tmp_path / 'existing.db'}"
    config = alembic_config(url)
    command.upgrade(config, "0020_retire_evaluation")
    engine = create_engine(url)
    with engine.begin() as db:
        for name, source, tool in [
            ("sandbox", "builtin", "sandbox_execute"),
            ("analysis", "custom", "sandbox_execute"),
            ("web-research", "builtin", "web_search"),
        ]:
            db.execute(
                text("""
                INSERT INTO capability_skill_profiles
                  (name, version, description, instructions, allowed_tools_json, required_roles_json,
                   required_secrets_json, enabled, source,created_at,updated_at)
                VALUES (:name, '1.0.0', 'details', 'guide', :tools, '[]','[]',1, :source,
                        CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)
            """),
                {"name": name, "source": source, "tools": json.dumps([tool])},
            )
    command.upgrade(config, "head")
    with engine.connect() as db:
        assert db.execute(
            text(
                "SELECT name, enabled, instructions FROM capability_skill_profiles ORDER BY name"
            )
        ).all() == [
            ("analysis", 0, "guide"),
            ("web-research", 1, "guide"),
        ]
    engine.dispose()


RETIRED_TABLES = {
    "rag_evaluation_datasets",
    "rag_evaluation_cases",
    "rag_evaluation_jobs",
    "checkpoint_migrations",
    "checkpoints",
    "checkpoint_blobs",
    "checkpoint_writes",
}


def test_retired_schema_groups_with_historical_data_are_preserved(tmp_path):
    url = f"sqlite:///{tmp_path / 'legacy.db'}"
    config = alembic_config(url)
    command.upgrade(config, "0021_retire_sandbox")
    engine = create_engine(url)
    with engine.begin() as db:
        db.execute(
            text("""
            INSERT INTO rag_evaluation_datasets
                (id, name, fingerprint, payload_json, case_count, created_at, updated_at)
            VALUES ('ds', 'retired', :digest, '{}', 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
        """),
            {"digest": "d" * 64},
        )
        db.execute(
            text("""
            INSERT INTO checkpoint_blobs
                (thread_id, checkpoint_ns, channel, version, type, blob)
            VALUES ('t', '', 'old', '1', 'bytes', :data)
        """),
            {"data": b"history"},
        )
    command.upgrade(config, "head")
    assert RETIRED_TABLES.issubset(inspect(engine).get_table_names())
    with engine.connect() as db:
        assert db.scalar(text("SELECT blob FROM checkpoint_blobs")) == b"history"
        assert db.scalar(text("SELECT id FROM rag_evaluation_datasets")) == "ds"
    engine.dispose()


def test_outbox_upgrade_preserves_pending_attempts_and_unrelated_records(tmp_path):
    _check_outbox_upgrade(f"sqlite:///{tmp_path / 'pending.db'}")


def test_postgres_outbox_upgrade():
    """在独立的临时 schema 内走完整的旧库升级路径。"""
    url = os.getenv("MIGRATIONS_POSTGRES_TEST_URL")
    if not url:
        pytest.skip("MIGRATIONS_POSTGRES_TEST_URL is not configured")
    schema = f"migration_{uuid4().hex}"
    engine = create_engine(url)
    with engine.begin() as db:
        db.execute(CreateSchema(schema))
    try:
        isolated = engine.url.update_query_dict({"options": f"-csearch_path={schema}"})
        _check_outbox_upgrade(isolated.render_as_string(hide_password=False))
    finally:
        with engine.begin() as db:
            db.execute(DropSchema(schema, cascade=True))
        engine.dispose()


def _check_outbox_upgrade(url):
    config = alembic_config(url)
    command.upgrade(config, "0019_structured_output_method")
    engine = create_engine(url)
    with engine.begin() as db:
        db.execute(
            User.__table__.insert(),
            {"id": 1, "username": "owner", "password_hash": "unused"},
        )
        db.execute(
            Thread.__table__.insert(), {"id": 1, "user_id": 1, "thread_id": "history"}
        )
        db.execute(
            Run.__table__.insert(),
            {
                "id": "run_old",
                "user_id": 1,
                "thread_ref_id": 1,
                "idempotency_key": "request",
                "request_hash": "a" * 64,
                "last_event_sequence": 6,
            },
        )
        for n in range(1, 7):
            db.execute(
                text("""
                INSERT INTO run_events(event_id,run_id,sequence,schema_version,event_type,payload_json,created_at)
                VALUES (:eid,'run_old',:n,1,'message.delta',:data,'2026-01-01 11:00:00')
            """),
                {"eid": f"evt_{n}", "n": n, "data": json.dumps({"delta": f"片段{n}"})},
            )
        # 1 已发布，2 待重试，3 只有日志，4～6 正文、会话、协议不符，7 是孤行。
        # 1、2 各有一条重复记录。重复待发不能覆盖已发，也不能压低重试次数。
        sent_at = "2026-01-01 12:00:00"
        for n, sent, attempts in (
            (1, sent_at, 1),
            (2, None, 2),
            (4, None, 4),
            (5, None, 5),
            (6, None, 6),
            (7, None, 7),
            (1, None, 8),
            (2, None, 1),
        ):
            event = {
                "thread_id": "other" if n == 5 else "history",
                "schema_version": 2 if n == 6 else 1,
                "timestamp": "2026-01-01T11:00:00Z",
                "event_id": f"evt_{n}",
                "type": "message.delta",
                "sequence": n,
                "run_id": "run_old",
                "data": {"delta": "旧内容" if n == 4 else f"片段{n}"},
            }
            db.execute(
                text("""
                INSERT INTO transaction_outbox(topic,aggregate_id,payload_json,published_at,attempts,created_at)
                VALUES ('run_event','run_old',:payload,:sent,:attempts,'2026-01-01 11:00:00')
            """),
                {
                    "payload": json.dumps(event),
                    "sent": sent,
                    "attempts": attempts,
                },
            )
    command.upgrade(config, "head")
    command.upgrade(config, "head")
    with engine.connect() as db:
        sent, attempts = db.execute(
            text(
                "SELECT published_at,publish_attempts FROM run_events WHERE sequence=1"
            )
        ).one()
        assert str(sent) == "2026-01-01 12:00:00"
        assert attempts == 1
        legacy = db.scalars(
            text("SELECT payload_json FROM legacy_transaction_outbox ORDER BY id")
        )
        assert [
            (json.loads(p) if isinstance(p, str) else p)["event_id"] for p in legacy
        ] == ["evt_4", "evt_5", "evt_6", "evt_7", "evt_1", "evt_2"]
        assert (
            db.scalar(text("SELECT publish_attempts FROM run_events WHERE sequence=2"))
            == 2
        )
    journal = RunEventJournal(sessionmaker(bind=engine))
    assert [(item.event.sequence, item.outbox_id) for item in journal.pending(10)] == [
        (2, 2)
    ]
    events = journal.read_after(username="owner", run_id="run_old")
    assert [event.data["delta"] for event in events] == [
        f"片段{n}" for n in range(1, 7)
    ]
    engine.dispose()


class MigrationTests(unittest.TestCase):
    def test_empty_database_upgrades_to_canonical_schema(self):
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "schema.db"
            url = f"sqlite:///{database_path}"
            config = alembic_config(url)

            command.upgrade(config, "head")
            engine = create_engine(url)
            inspector = inspect(engine)
            tables = set(inspector.get_table_names())
            self.assertTrue(
                {
                    "runs",
                    "run_events",
                    "run_checkpoints",
                    "threads",
                    "messages",
                    "documents",
                    "document_versions",
                    "index_jobs",
                    "model_profiles",
                    "model_assignments",
                    "document_cleanup_jobs",
                    "document_retirement_jobs",
                    "index_manifests",
                }.issubset(tables)
            )
            self.assertTrue({"chat_sessions", "chat_messages"}.isdisjoint(tables))
            self.assertTrue(
                {
                    "thread_id",
                    "status",
                    "version",
                    "message_count",
                    "last_sequence",
                }.issubset(
                    {column["name"] for column in inspector.get_columns("threads")}
                )
            )
            self.assertFalse(RETIRED_TABLES & tables)
            self.assertFalse(
                {"transaction_outbox", "legacy_transaction_outbox"} & tables
            )
            for table, name in [
                ("users", "id"),
                ("threads", "id"),
                ("messages", "id"),
                ("index_jobs", "document_version_id"),
            ]:
                self.assertNotIn(
                    f"ix_{table}_{name}",
                    {i["name"] for i in inspector.get_indexes(table)},
                )
            self.assertIn(
                "uq_index_job_document_version",
                {c["name"] for c in inspector.get_unique_constraints("index_jobs")},
            )
            self.assertTrue(
                {
                    "tool_call_id",
                    "audit_key",
                    "tool_version",
                    "skill_name",
                    "result_size",
                    "reason_code",
                    "policy_version",
                    "policy_hash",
                }.issubset(
                    {column["name"] for column in inspector.get_columns("tool_audits")}
                )
            )
            self.assertIn(
                {"run_id", "audit_key"},
                {
                    frozenset(constraint["column_names"])
                    for constraint in inspector.get_unique_constraints("tool_audits")
                },
            )
            self.assertTrue(
                {
                    "thread_ref_id",
                    "run_id",
                    "sequence",
                    "content_json",
                    "status",
                }.issubset(
                    {column["name"] for column in inspector.get_columns("messages")}
                )
            )
            self.assertIn(
                {"user_id", "thread_id"},
                {
                    frozenset(constraint["column_names"])
                    for constraint in inspector.get_unique_constraints("threads")
                },
            )
            self.assertEqual(
                {
                    frozenset({"thread_ref_id", "sequence"}),
                    frozenset({"thread_ref_id", "client_message_id"}),
                },
                {
                    frozenset(constraint["column_names"])
                    for constraint in inspector.get_unique_constraints("messages")
                },
            )
            self.assertTrue(
                {
                    "skill_name",
                    "skill_version",
                    "skill_content_hash",
                    "skill_activation_source",
                    "tenant_id",
                    "channel",
                    "approved_tools_json",
                    "model_catalog_hash",
                    "model_snapshot_json",
                }.issubset({column["name"] for column in inspector.get_columns("runs")})
            )
            self.assertTrue(
                {
                    "display_name",
                    "provider",
                    "model_name",
                    "base_url",
                    "timeout_seconds",
                    "supports_stream",
                    "supports_structured_output",
                    "enabled",
                    "source",
                    "version",
                }.issubset(
                    {
                        column["name"]
                        for column in inspector.get_columns("model_profiles")
                    }
                )
            )
            self.assertIn(
                "ix_refresh_tokens_expires_at",
                {index["name"] for index in inspector.get_indexes("refresh_tokens")},
            )
            self.assertNotIn("document_catalog_states", tables)
            version_columns = {
                column["name"] for column in inspector.get_columns("document_versions")
            }
            self.assertNotIn("storage_layout", version_columns)
            self.assertNotIn("legacy_identity", version_columns)
            engine.dispose()

    def test_canonical_thread_schema_migration_preserves_rows(self):
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "canonical-thread.db"
            url = f"sqlite:///{database_path}"
            config = alembic_config(url)
            command.upgrade(config, "0012_remove_document_compat")

            engine = create_engine(url)
            with engine.begin() as connection:
                connection.execute(
                    text(
                        """
                        INSERT INTO users (
                            id, username, password_hash, role, created_at
                        ) VALUES (1, 'alice', 'hash', 'user', CURRENT_TIMESTAMP)
                        """
                    )
                )
                connection.execute(
                    text(
                        """
                        INSERT INTO chat_sessions (
                            id, user_id, session_id, status, version,
                            message_count, last_sequence, metadata_json,
                            updated_at, created_at
                        ) VALUES (
                            1, 1, 'thread-1', 'active', 1,
                            1, 1, '{}', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
                        )
                        """
                    )
                )
                connection.execute(
                    text(
                        """
                        INSERT INTO runs (
                            id, thread_ref_id, user_id, tenant_id, channel,
                            approved_tools_json, status, idempotency_key,
                            request_hash, model_name, on_disconnect,
                            multitask_strategy, fencing_token, last_event_sequence,
                            input_tokens, output_tokens, cost, created_at, updated_at
                        ) VALUES (
                            'run-1', 1, 1, 'default', 'chat', '[]',
                            'completed', 'key-1', :request_hash, 'answer',
                            'continue', 'reject', 1, 0, 0, 0, 0,
                            CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
                        )
                        """
                    ),
                    {"request_hash": "a" * 64},
                )
                connection.execute(
                    text(
                        """
                        INSERT INTO chat_messages (
                            id, session_ref_id, message_type, content,
                            timestamp, sequence, status, updated_at
                        ) VALUES (
                            1, 1, 'human', 'hello', CURRENT_TIMESTAMP,
                            1, 'completed', CURRENT_TIMESTAMP
                        )
                        """
                    )
                )
            engine.dispose()

            command.upgrade(config, "head")
            engine = create_engine(url)
            inspector = inspect(engine)
            self.assertTrue(
                {"chat_sessions", "chat_messages"}.isdisjoint(
                    inspector.get_table_names()
                )
            )
            with engine.connect() as connection:
                thread = connection.execute(
                    text("SELECT thread_id FROM threads WHERE id = 1")
                ).scalar_one()
                message = connection.execute(
                    text("SELECT thread_ref_id, content FROM messages WHERE id = 1")
                ).one()
                channel = connection.execute(
                    text("SELECT channel FROM runs WHERE id = 'run-1'")
                ).scalar_one()
                model_snapshot = connection.execute(
                    text(
                        "SELECT model_catalog_hash, model_snapshot_json "
                        "FROM runs WHERE id = 'run-1'"
                    )
                ).one()
            self.assertEqual("thread-1", thread)
            self.assertEqual((1, "hello"), tuple(message))
            self.assertEqual("run", channel)
            self.assertEqual(64, len(model_snapshot.model_catalog_hash))
            snapshot_payload = json.loads(model_snapshot.model_snapshot_json)
            self.assertEqual(
                model_snapshot.model_catalog_hash,
                snapshot_payload["catalog_hash"],
            )
            self.assertEqual(
                "answer",
                next(iter(snapshot_payload["assignments"])),
            )
            engine.dispose()

            with self.assertRaises(RuntimeError):
                command.downgrade(config, "0012_remove_document_compat")

    def test_refresh_token_retention_index_upgrades_and_downgrades_one_step(self):
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "refresh-retention.db"
            url = f"sqlite:///{database_path}"
            config = alembic_config(url)
            command.upgrade(config, "0010_guardrails_and_sandbox")

            engine = create_engine(url)
            self.assertNotIn(
                "ix_refresh_tokens_expires_at",
                {
                    index["name"]
                    for index in inspect(engine).get_indexes("refresh_tokens")
                },
            )
            engine.dispose()

            command.upgrade(config, "0011_refresh_token_retention")
            engine = create_engine(url)
            self.assertIn(
                "ix_refresh_tokens_expires_at",
                {
                    index["name"]
                    for index in inspect(engine).get_indexes("refresh_tokens")
                },
            )
            engine.dispose()

            command.downgrade(config, "0010_guardrails_and_sandbox")
            engine = create_engine(url)
            self.assertNotIn(
                "ix_refresh_tokens_expires_at",
                {
                    index["name"]
                    for index in inspect(engine).get_indexes("refresh_tokens")
                },
            )
            engine.dispose()

    def test_guardrail_context_migrates_existing_runs_and_downgrades_one_step(self):
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "guardrail-context.db"
            url = f"sqlite:///{database_path}"
            config = alembic_config(url)
            command.upgrade(config, "0009_skill_tool_registry")

            engine = create_engine(url)
            with engine.begin() as connection:
                connection.execute(
                    text(
                        """
                        INSERT INTO users (
                            id, username, password_hash, role, created_at
                        ) VALUES (1, 'legacy', 'hash', 'user', CURRENT_TIMESTAMP)
                        """
                    )
                )
                connection.execute(
                    text(
                        """
                        INSERT INTO chat_sessions (
                            id, user_id, session_id, status, version,
                            message_count, last_sequence, metadata_json,
                            updated_at, created_at
                        ) VALUES (
                            1, 1, 'legacy-thread', 'active', 0,
                            0, 0, '{}', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
                        )
                        """
                    )
                )
                connection.execute(
                    text(
                        """
                        INSERT INTO runs (
                            id, thread_ref_id, user_id, status, idempotency_key,
                            request_hash, model_name, on_disconnect,
                            multitask_strategy, fencing_token, last_event_sequence,
                            input_tokens, output_tokens, cost, created_at, updated_at
                        ) VALUES (
                            'run_legacy', 1, 1, 'pending', 'legacy-key',
                            :request_hash, 'answer', 'continue', 'reject', 1, 0,
                            0, 0, 0, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
                        )
                        """
                    ),
                    {"request_hash": "a" * 64},
                )
                connection.execute(
                    text(
                        """
                        INSERT INTO tool_audits (
                            user_id, thread_id, run_id, tool_call_id, audit_key,
                            tool_name, tool_version, skill_name, decision, success,
                            error_code, duration_ms, result_size, metadata_json,
                            created_at
                        ) VALUES (
                            1, 'legacy-thread', 'run_legacy', 'call-1', :audit_key,
                            'legacy_tool', '1.0.0', '', 'allowed', 1,
                            NULL, 3, 4, '{}', CURRENT_TIMESTAMP
                        )
                        """
                    ),
                    {"audit_key": "b" * 64},
                )
            engine.dispose()

            command.upgrade(config, "0010_guardrails_and_sandbox")
            engine = create_engine(url)
            with engine.connect() as connection:
                migrated_run = (
                    connection.execute(
                        text(
                            """
                        SELECT tenant_id, channel, approved_tools_json
                        FROM runs WHERE id = 'run_legacy'
                        """
                        )
                    )
                    .mappings()
                    .one()
                )
                migrated_audit = (
                    connection.execute(
                        text(
                            """
                        SELECT reason_code, policy_version, policy_hash
                        FROM tool_audits WHERE run_id = 'run_legacy'
                        """
                        )
                    )
                    .mappings()
                    .one()
                )
            self.assertEqual("default", migrated_run["tenant_id"])
            self.assertEqual("chat", migrated_run["channel"])
            self.assertIn(migrated_run["approved_tools_json"], ("[]", []))
            self.assertEqual(
                {
                    "reason_code": None,
                    "policy_version": None,
                    "policy_hash": None,
                },
                dict(migrated_audit),
            )
            engine.dispose()

            command.downgrade(config, "0009_skill_tool_registry")
            engine = create_engine(url)
            inspector = inspect(engine)
            self.assertTrue(
                {"tenant_id", "channel", "approved_tools_json"}.isdisjoint(
                    {column["name"] for column in inspector.get_columns("runs")}
                )
            )
            self.assertTrue(
                {"reason_code", "policy_version", "policy_hash"}.isdisjoint(
                    {column["name"] for column in inspector.get_columns("tool_audits")}
                )
            )
            with engine.connect() as connection:
                self.assertEqual(
                    "run_legacy",
                    connection.execute(
                        text("SELECT id FROM runs WHERE id = 'run_legacy'")
                    ).scalar_one(),
                )
            engine.dispose()

            command.downgrade(config, "base")
            engine = create_engine(url)
            remaining = set(inspect(engine).get_table_names())
            self.assertLessEqual(remaining, {"alembic_version"})
            engine.dispose()

    def test_skill_tool_registry_migrates_legacy_audits_and_downgrades_one_step(self):
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "legacy-audit.db"
            url = f"sqlite:///{database_path}"
            config = alembic_config(url)
            command.upgrade(config, "0008_indexing_worker")

            engine = create_engine(url)
            with engine.begin() as connection:
                connection.execute(
                    text(
                        """
                        INSERT INTO tool_audits (
                            id, user_id, thread_id, run_id, tool_name, decision,
                            success, error_code, duration_ms, metadata_json, created_at
                        ) VALUES (
                            41, NULL, 'legacy-thread', NULL, 'legacy_tool', 'allowed',
                            1, NULL, 7, '{}', CURRENT_TIMESTAMP
                        )
                        """
                    )
                )
            engine.dispose()

            command.upgrade(config, "0009_skill_tool_registry")
            engine = create_engine(url)
            with engine.connect() as connection:
                migrated = (
                    connection.execute(
                        text(
                            """
                        SELECT audit_key, tool_call_id, tool_version, skill_name,
                               result_size
                        FROM tool_audits WHERE id = 41
                        """
                        )
                    )
                    .mappings()
                    .one()
                )
            self.assertEqual(
                hashlib.sha256(b"legacy-tool-audit:41").hexdigest(),
                migrated["audit_key"],
            )
            self.assertIsNone(migrated["tool_call_id"])
            self.assertEqual("", migrated["tool_version"])
            self.assertEqual("", migrated["skill_name"])
            self.assertEqual(0, migrated["result_size"])
            self.assertFalse(migrated["audit_key"].startswith("legacy-"))
            engine.dispose()

            command.downgrade(config, "0008_indexing_worker")
            engine = create_engine(url)
            columns = {
                column["name"] for column in inspect(engine).get_columns("tool_audits")
            }
            self.assertTrue(
                {
                    "tool_call_id",
                    "audit_key",
                    "tool_version",
                    "skill_name",
                    "result_size",
                }.isdisjoint(columns)
            )
            with engine.connect() as connection:
                remaining = (
                    connection.execute(
                        text(
                            "SELECT tool_name, duration_ms FROM tool_audits WHERE id = 41"
                        )
                    )
                    .mappings()
                    .one()
                )
            self.assertEqual("legacy_tool", remaining["tool_name"])
            self.assertEqual(7, remaining["duration_ms"])
            engine.dispose()

            command.downgrade(config, "base")


if __name__ == "__main__":
    unittest.main()
