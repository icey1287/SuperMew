"""SuperMew 初始业务表、发布约束和事件索引。"""

from alembic import op
import sqlalchemy as sa

revision = "0001_initial"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "capability_state",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("web_research_enabled", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "parent_chunks",
        sa.Column("chunk_id", sa.String(length=512), nullable=False),
        sa.Column("tenant_id", sa.String(length=64), nullable=False),
        sa.Column("knowledge_base_id", sa.String(length=64), nullable=False),
        sa.Column("document_id", sa.String(length=64), nullable=False),
        sa.Column("document_version_id", sa.String(length=64), nullable=False),
        sa.Column("section_id", sa.String(length=256), nullable=False),
        sa.Column("index_version", sa.String(length=64), nullable=False),
        sa.Column("acl_tags", sa.JSON(), nullable=False),
        sa.Column("content_hash", sa.CHAR(length=64), nullable=False),
        sa.Column("text", sa.Text(), nullable=True),
        sa.Column("filename", sa.String(length=255), nullable=False),
        sa.Column("file_type", sa.String(length=50), nullable=False),
        sa.Column("page_number", sa.Integer(), nullable=False),
        sa.Column("parent_chunk_id", sa.String(length=512), nullable=False),
        sa.Column("root_chunk_id", sa.String(length=512), nullable=False),
        sa.Column("chunk_level", sa.Integer(), nullable=False),
        sa.Column("chunk_idx", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint(
            "text IS NOT NULL OR (chunk_level = 2 AND parent_chunk_id <> '' AND parent_chunk_id = root_chunk_id AND parent_chunk_id <> chunk_id)",
            name="ck_parent_chunk_shared_text",
        ),
        sa.PrimaryKeyConstraint("chunk_id"),
    )
    op.create_index(
        op.f("ix_parent_chunks_document_version_id"),
        "parent_chunks",
        ["document_version_id"],
    )
    op.create_table(
        "users",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("username", sa.String(length=100), nullable=False),
        sa.Column("password_hash", sa.String(length=255), nullable=False),
        sa.Column("role", sa.String(length=20), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_users_username"), "users", ["username"], unique=True)
    op.create_table(
        "worker_heartbeats",
        sa.Column("worker_id", sa.String(length=128), nullable=False),
        sa.Column("worker_kind", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("started_at", sa.DateTime(), nullable=False),
        sa.Column("heartbeat_at", sa.DateTime(), nullable=False),
        sa.Column("stopped_at", sa.DateTime(), nullable=True),
        sa.Column("metadata_json", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint(
            "status IN ('starting', 'running', 'draining', 'stopped')",
            name="ck_worker_heartbeats_status",
        ),
        sa.PrimaryKeyConstraint("worker_id"),
    )
    op.create_index(
        "ix_worker_heartbeats_readiness",
        "worker_heartbeats",
        ["worker_kind", "status", "heartbeat_at"],
    )
    op.create_table(
        "capability_http_tool_profiles",
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("version", sa.String(length=64), nullable=False),
        sa.Column("description", sa.String(length=1000), nullable=False),
        sa.Column("group", sa.String(length=128), nullable=False),
        sa.Column("endpoint", sa.String(length=2048), nullable=False),
        sa.Column("method", sa.String(length=8), nullable=False),
        sa.Column("input_schema_json", sa.JSON(), nullable=False),
        sa.Column("static_headers_json", sa.JSON(), nullable=False),
        sa.Column("secret_headers_json", sa.JSON(), nullable=False),
        sa.Column("required_roles_json", sa.JSON(), nullable=False),
        sa.Column("requires_approval", sa.Boolean(), nullable=False),
        sa.Column("idempotent", sa.Boolean(), nullable=False),
        sa.Column("timeout_seconds", sa.Numeric(precision=10, scale=3), nullable=False),
        sa.Column("max_response_bytes", sa.Integer(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("created_by_user_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint(
            "method IN ('GET', 'POST')", name="ck_capability_http_tool_method"
        ),
        sa.CheckConstraint(
            "max_response_bytes >= 1024 AND max_response_bytes <= 8388608",
            name="ck_capability_http_tool_response_bytes",
        ),
        sa.CheckConstraint(
            "timeout_seconds > 0 AND timeout_seconds <= 120",
            name="ck_capability_http_tool_timeout",
        ),
        sa.ForeignKeyConstraint(
            ["created_by_user_id"], ["users.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("name"),
    )
    op.create_index(
        op.f("ix_capability_http_tool_profiles_created_by_user_id"),
        "capability_http_tool_profiles",
        ["created_by_user_id"],
    )
    op.create_table(
        "capability_skill_profiles",
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column("version", sa.String(length=64), nullable=False),
        sa.Column("description", sa.String(length=500), nullable=False),
        sa.Column("instructions", sa.Text(), nullable=False),
        sa.Column("allowed_tools_json", sa.JSON(), nullable=False),
        sa.Column("required_roles_json", sa.JSON(), nullable=False),
        sa.Column("required_secrets_json", sa.JSON(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("source", sa.String(length=24), nullable=False),
        sa.Column("created_by_user_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint(
            "source IN ('builtin', 'custom')", name="ck_capability_skill_source"
        ),
        sa.ForeignKeyConstraint(
            ["created_by_user_id"], ["users.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("name"),
    )
    op.create_index(
        op.f("ix_capability_skill_profiles_created_by_user_id"),
        "capability_skill_profiles",
        ["created_by_user_id"],
    )
    op.create_table(
        "knowledge_bases",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("tenant_id", sa.String(length=64), nullable=False),
        sa.Column("name", sa.String(length=160), nullable=False),
        sa.Column("owner_id", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("catalog_revision", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["owner_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("tenant_id", "name", name="uq_knowledge_base_tenant_name"),
    )
    op.create_index(
        op.f("ix_knowledge_bases_owner_id"), "knowledge_bases", ["owner_id"]
    )
    op.create_index(
        op.f("ix_knowledge_bases_tenant_id"), "knowledge_bases", ["tenant_id"]
    )
    op.create_table(
        "model_profiles",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("display_name", sa.String(length=120), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("model_name", sa.String(length=160), nullable=False),
        sa.Column("base_url", sa.String(length=512), nullable=False),
        sa.Column("timeout_seconds", sa.Numeric(precision=10, scale=3), nullable=False),
        sa.Column("supports_stream", sa.Boolean(), nullable=False),
        sa.Column("supports_structured_output", sa.Boolean(), nullable=False),
        sa.Column(
            "structured_output_method",
            sa.String(length=32),
            server_default="json_schema",
            nullable=False,
        ),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("source", sa.String(length=24), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_by_user_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint(
            "structured_output_method IN ('json_schema', 'function_calling')",
            name="ck_model_profile_structured_output_method",
        ),
        sa.CheckConstraint(
            "timeout_seconds > 0 AND timeout_seconds <= 600",
            name="ck_model_profile_timeout_range",
        ),
        sa.CheckConstraint("version >= 1", name="ck_model_profile_version_positive"),
        sa.ForeignKeyConstraint(
            ["created_by_user_id"], ["users.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("display_name", name="uq_model_profile_display_name"),
    )
    op.create_index(
        op.f("ix_model_profiles_created_by_user_id"),
        "model_profiles",
        ["created_by_user_id"],
    )
    op.create_index(op.f("ix_model_profiles_provider"), "model_profiles", ["provider"])
    op.create_table(
        "refresh_tokens",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("revoked_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("token_hash"),
    )
    op.create_index(
        op.f("ix_refresh_tokens_expires_at"), "refresh_tokens", ["expires_at"]
    )
    op.create_index(op.f("ix_refresh_tokens_user_id"), "refresh_tokens", ["user_id"])
    op.create_table(
        "sql_assistant_profiles",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("dsn_secret_name", sa.String(length=128), nullable=False),
        sa.Column("expected_role", sa.String(length=63), nullable=False),
        sa.Column("allowed_schemas_json", sa.JSON(), nullable=False),
        sa.Column("allowed_tables_json", sa.JSON(), nullable=False),
        sa.Column("sensitive_columns_json", sa.JSON(), nullable=False),
        sa.Column(
            "statement_timeout_seconds",
            sa.Numeric(precision=10, scale=3),
            nullable=False,
        ),
        sa.Column("max_rows", sa.Integer(), nullable=False),
        sa.Column("max_result_bytes", sa.Integer(), nullable=False),
        sa.Column(
            "max_estimated_cost", sa.Numeric(precision=18, scale=3), nullable=False
        ),
        sa.Column("max_estimated_rows", sa.Integer(), nullable=False),
        sa.Column("max_estimated_bytes", sa.Integer(), nullable=False),
        sa.Column(
            "catalog_cache_ttl_seconds",
            sa.Numeric(precision=10, scale=3),
            nullable=False,
        ),
        sa.Column("updated_by_user_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint(
            "max_result_bytes >= 1024 AND max_result_bytes <= 16777216",
            name="ck_sql_assistant_profile_result_bytes",
        ),
        sa.CheckConstraint(
            "max_rows >= 1 AND max_rows <= 10000",
            name="ck_sql_assistant_profile_max_rows",
        ),
        sa.CheckConstraint(
            "statement_timeout_seconds > 0 AND statement_timeout_seconds <= 120",
            name="ck_sql_assistant_profile_statement_timeout",
        ),
        sa.ForeignKeyConstraint(
            ["updated_by_user_id"], ["users.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_sql_assistant_profiles_updated_by_user_id"),
        "sql_assistant_profiles",
        ["updated_by_user_id"],
    )
    op.create_table(
        "threads",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("thread_id", sa.String(length=120), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("message_count", sa.Integer(), nullable=False),
        sa.Column("last_sequence", sa.Integer(), nullable=False),
        sa.Column("metadata_json", sa.JSON(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", "thread_id", name="uq_user_thread"),
    )
    op.create_index(op.f("ix_threads_thread_id"), "threads", ["thread_id"])
    op.create_index(op.f("ix_threads_user_id"), "threads", ["user_id"])
    documents = op.create_table(
        "documents",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("tenant_id", sa.String(length=64), nullable=False),
        sa.Column("knowledge_base_id", sa.String(length=64), nullable=False),
        sa.Column("canonical_name", sa.String(length=255), nullable=False),
        sa.Column("owner_id", sa.Integer(), nullable=False),
        sa.Column("current_version_id", sa.String(length=64), nullable=True),
        sa.Column("pending_version_id", sa.String(length=64), nullable=True),
        sa.Column("publication_fence", sa.Integer(), nullable=False),
        sa.Column("version_counter", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("deleted_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["current_version_id"],
            ["document_versions.id"],
            name="fk_documents_current_version",
            ondelete="SET NULL",
            use_alter=True,
        ),
        sa.ForeignKeyConstraint(
            ["knowledge_base_id"], ["knowledge_bases.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(["owner_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["pending_version_id"],
            ["document_versions.id"],
            name="fk_documents_pending_version",
            ondelete="SET NULL",
            use_alter=True,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "knowledge_base_id", "canonical_name", name="uq_document_canonical_name"
        ),
    )
    op.create_index(
        op.f("ix_documents_knowledge_base_id"), "documents", ["knowledge_base_id"]
    )
    op.create_index(op.f("ix_documents_owner_id"), "documents", ["owner_id"])
    op.create_index(op.f("ix_documents_tenant_id"), "documents", ["tenant_id"])
    op.create_table(
        "model_assignments",
        sa.Column("role", sa.String(length=32), nullable=False),
        sa.Column("profile_id", sa.String(length=64), nullable=False),
        sa.Column("updated_by_user_id", sa.Integer(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["profile_id"], ["model_profiles.id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["updated_by_user_id"], ["users.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("role"),
    )
    op.create_index(
        op.f("ix_model_assignments_profile_id"), "model_assignments", ["profile_id"]
    )
    op.create_index(
        op.f("ix_model_assignments_updated_by_user_id"),
        "model_assignments",
        ["updated_by_user_id"],
    )
    op.create_table(
        "runs",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("thread_ref_id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("tenant_id", sa.String(length=64), nullable=False),
        sa.Column("channel", sa.String(length=32), nullable=False),
        sa.Column("approved_tools_json", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("request_hash", sa.String(length=64), nullable=False),
        sa.Column("model_name", sa.String(length=160), nullable=False),
        sa.Column("model_catalog_hash", sa.CHAR(length=64), nullable=False),
        sa.Column("model_snapshot_json", sa.JSON(), nullable=False),
        sa.Column("on_disconnect", sa.String(length=16), nullable=False),
        sa.Column("multitask_strategy", sa.String(length=24), nullable=False),
        sa.Column("fencing_token", sa.Integer(), nullable=False),
        sa.Column("user_message_id", sa.Integer(), nullable=True),
        sa.Column("assistant_message_id", sa.Integer(), nullable=True),
        sa.Column("supersedes_run_id", sa.String(length=64), nullable=True),
        sa.Column("last_event_sequence", sa.Integer(), nullable=False),
        sa.Column("owner_worker_id", sa.String(length=128), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(), nullable=True),
        sa.Column("deadline_at", sa.DateTime(), nullable=True),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("error_detail_redacted", sa.Text(), nullable=True),
        sa.Column("skill_name", sa.String(length=64), nullable=True),
        sa.Column("skill_version", sa.String(length=64), nullable=True),
        sa.Column("skill_content_hash", sa.CHAR(length=64), nullable=True),
        sa.Column("skill_activation_source", sa.String(length=32), nullable=True),
        sa.Column("input_tokens", sa.Integer(), nullable=False),
        sa.Column("output_tokens", sa.Integer(), nullable=False),
        sa.Column("cost", sa.Numeric(precision=18, scale=6), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint(
            "(skill_name IS NULL AND skill_version IS NULL AND skill_content_hash IS NULL AND skill_activation_source IS NULL) OR (skill_name IS NOT NULL AND skill_version IS NOT NULL AND skill_content_hash IS NOT NULL AND skill_activation_source IS NOT NULL)",
            name="ck_runs_skill_snapshot_complete",
        ),
        sa.CheckConstraint(
            "length(model_catalog_hash) = 64", name="ck_runs_model_catalog_hash_length"
        ),
        sa.ForeignKeyConstraint(["thread_ref_id"], ["threads.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("assistant_message_id", name="uq_run_assistant_message"),
        sa.UniqueConstraint(
            "user_id",
            "thread_ref_id",
            "idempotency_key",
            name="uq_run_user_thread_idempotency",
        ),
    )
    op.create_index(op.f("ix_runs_status"), "runs", ["status"])
    op.create_index(op.f("ix_runs_thread_ref_id"), "runs", ["thread_ref_id"])
    op.create_index(op.f("ix_runs_user_id"), "runs", ["user_id"])
    op.create_index(
        "uq_runs_one_active_per_thread",
        "runs",
        ["thread_ref_id"],
        unique=True,
        postgresql_where=sa.text(
            "status IN ('pending', 'running', 'waiting_input', 'cancelling')"
        ),
        sqlite_where=sa.text(
            "status IN ('pending', 'running', 'waiting_input', 'cancelling')"
        ),
    )
    op.create_table(
        "document_retirement_jobs",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("document_id", sa.String(length=64), nullable=False),
        sa.Column("tenant_id", sa.String(length=64), nullable=False),
        sa.Column("canonical_name", sa.String(length=255), nullable=False),
        sa.Column("publication_fence", sa.BigInteger(), nullable=False),
        sa.Column("cleanup_version_ids_json", sa.JSON(), nullable=False),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["document_id"], ["documents.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_document_retirement_jobs_document_id"),
        "document_retirement_jobs",
        ["document_id"],
    )
    op.create_index(
        "ix_document_retirement_jobs_tenant_created",
        "document_retirement_jobs",
        ["tenant_id", "created_at"],
    )
    op.create_table(
        "document_versions",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("document_id", sa.String(length=64), nullable=False),
        sa.Column("content_sha256", sa.String(length=64), nullable=False),
        sa.Column("build_fingerprint", sa.CHAR(length=64), nullable=False),
        sa.Column("version_number", sa.Integer(), nullable=False),
        sa.Column("source_object_key", sa.String(length=512), nullable=False),
        sa.Column("media_type", sa.String(length=160), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("parser_version", sa.String(length=64), nullable=False),
        sa.Column("chunker_version", sa.String(length=64), nullable=False),
        sa.Column("embedding_model", sa.String(length=160), nullable=False),
        sa.Column("index_version", sa.String(length=64), nullable=False),
        sa.Column("vector_collection", sa.String(length=160), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("chunk_count", sa.Integer(), nullable=False),
        sa.Column("parent_chunk_count", sa.Integer(), nullable=False),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("error_detail_redacted", sa.Text(), nullable=True),
        sa.Column("published_at", sa.DateTime(), nullable=True),
        sa.Column("superseded_at", sa.DateTime(), nullable=True),
        sa.Column("cleanup_after", sa.DateTime(), nullable=True),
        sa.Column("index_cleaned_at", sa.DateTime(), nullable=True),
        sa.Column("cleanup_error_code", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint(
            "status IN ('uploaded', 'parsing', 'indexing', 'staged', 'ready', 'failed', 'superseded')",
            name="ck_document_versions_status",
        ),
        sa.ForeignKeyConstraint(["document_id"], ["documents.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "document_id", "version_number", name="uq_document_version_number"
        ),
    )
    op.create_index(
        "ix_document_versions_cleanup_after", "document_versions", ["cleanup_after"]
    )
    op.create_index(
        op.f("ix_document_versions_content_sha256"),
        "document_versions",
        ["content_sha256"],
    )
    op.create_index(
        op.f("ix_document_versions_document_id"), "document_versions", ["document_id"]
    )
    op.create_index(
        op.f("ix_document_versions_status"), "document_versions", ["status"]
    )
    op.create_index(
        "uq_document_content_build_active",
        "document_versions",
        ["document_id", "content_sha256", "build_fingerprint"],
        unique=True,
        postgresql_where=sa.text(
            "status IN ('uploaded', 'parsing', 'indexing', 'staged', 'ready')"
        ),
        sqlite_where=sa.text(
            "status IN ('uploaded', 'parsing', 'indexing', 'staged', 'ready')"
        ),
    )
    op.create_table(
        "messages",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("thread_ref_id", sa.Integer(), nullable=False),
        sa.Column("run_id", sa.String(length=64), nullable=True),
        sa.Column("client_message_id", sa.String(length=128), nullable=True),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("message_type", sa.String(length=20), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("timestamp", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("rag_trace", sa.JSON(), nullable=True),
        sa.ForeignKeyConstraint(["run_id"], ["runs.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["thread_ref_id"], ["threads.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "thread_ref_id", "client_message_id", name="uq_message_client_id"
        ),
        sa.UniqueConstraint(
            "thread_ref_id", "sequence", name="uq_message_thread_sequence"
        ),
    )
    op.create_index(op.f("ix_messages_run_id"), "messages", ["run_id"])
    op.create_index(op.f("ix_messages_status"), "messages", ["status"])
    op.create_index(op.f("ix_messages_thread_ref_id"), "messages", ["thread_ref_id"])
    op.create_table(
        "run_checkpoints",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("run_id", sa.String(length=64), nullable=False),
        sa.Column("checkpoint_id", sa.String(length=128), nullable=False),
        sa.Column("hitl_token", sa.String(length=128), nullable=False),
        sa.Column("resume_idempotency_key", sa.String(length=128), nullable=True),
        sa.Column("resume_answer", sa.Text(), nullable=True),
        sa.Column("state_json", sa.JSON(), nullable=False),
        sa.Column("consumed_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["run_id"], ["runs.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("hitl_token"),
        sa.UniqueConstraint("run_id", "checkpoint_id", name="uq_run_checkpoint"),
        sa.UniqueConstraint(
            "run_id",
            "resume_idempotency_key",
            name="uq_run_checkpoint_resume_idempotency",
        ),
    )
    op.create_table(
        "run_events",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("event_id", sa.String(length=80), nullable=False),
        sa.Column("run_id", sa.String(length=64), nullable=False),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("schema_version", sa.Integer(), nullable=False),
        sa.Column("event_type", sa.String(length=80), nullable=False),
        sa.Column("publish_attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("published_at", sa.DateTime(), nullable=True),
        sa.Column("payload_json", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["run_id"], ["runs.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("event_id"),
        sa.UniqueConstraint("run_id", "sequence", name="uq_run_event_sequence"),
    )
    op.create_index(
        "ix_run_events_pending",
        "run_events",
        ["id"],
        unique=False,
        postgresql_where=sa.text("published_at IS NULL"),
        sqlite_where=sa.text("published_at IS NULL"),
    )
    op.create_table(
        "tool_audits",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=True),
        sa.Column("thread_id", sa.String(length=120), nullable=False),
        sa.Column("run_id", sa.String(length=64), nullable=True),
        sa.Column("tool_call_id", sa.String(length=128), nullable=True),
        sa.Column("audit_key", sa.CHAR(length=64), nullable=False),
        sa.Column("tool_name", sa.String(length=128), nullable=False),
        sa.Column("tool_version", sa.String(length=64), nullable=False),
        sa.Column("skill_name", sa.String(length=64), nullable=False),
        sa.Column("decision", sa.String(length=32), nullable=False),
        sa.Column("reason_code", sa.String(length=64), nullable=True),
        sa.Column("policy_version", sa.String(length=64), nullable=True),
        sa.Column("policy_hash", sa.CHAR(length=64), nullable=True),
        sa.Column("success", sa.Boolean(), nullable=False),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=False),
        sa.Column("result_size", sa.Integer(), nullable=False),
        sa.Column("metadata_json", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["run_id"], ["runs.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("run_id", "audit_key", name="uq_tool_audit_run_key"),
    )
    op.create_index(op.f("ix_tool_audits_run_id"), "tool_audits", ["run_id"])
    op.create_index(
        op.f("ix_tool_audits_tool_call_id"), "tool_audits", ["tool_call_id"]
    )
    op.create_index(op.f("ix_tool_audits_tool_name"), "tool_audits", ["tool_name"])
    op.create_index(op.f("ix_tool_audits_user_id"), "tool_audits", ["user_id"])
    op.create_table(
        "document_cleanup_jobs",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("document_version_id", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("current_step", sa.String(length=64), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("max_attempts", sa.Integer(), nullable=False),
        sa.Column("owner_worker_id", sa.String(length=128), nullable=True),
        sa.Column("execution_fence", sa.BigInteger(), nullable=False),
        sa.Column("lease_expires_at", sa.DateTime(), nullable=True),
        sa.Column("heartbeat_at", sa.DateTime(), nullable=True),
        sa.Column("next_retry_at", sa.DateTime(), nullable=True),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("error_detail_redacted", sa.Text(), nullable=True),
        sa.Column("step_state_json", sa.JSON(), nullable=False),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint(
            "status IN ('pending', 'running', 'retry_wait', 'completed', 'dead_letter')",
            name="ck_document_cleanup_jobs_status",
        ),
        sa.ForeignKeyConstraint(
            ["document_version_id"], ["document_versions.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "document_version_id", name="uq_document_cleanup_job_document_version"
        ),
    )
    op.create_index(
        "ix_document_cleanup_jobs_claim_expired",
        "document_cleanup_jobs",
        ["status", "lease_expires_at", "created_at"],
    )
    op.create_index(
        "ix_document_cleanup_jobs_claim_ready",
        "document_cleanup_jobs",
        ["status", "next_retry_at", "created_at"],
    )
    op.create_table(
        "index_jobs",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("document_version_id", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("current_step", sa.String(length=64), nullable=False),
        sa.Column("progress", sa.Integer(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("max_attempts", sa.Integer(), nullable=False),
        sa.Column("publication_fence", sa.Integer(), nullable=False),
        sa.Column("execution_fence", sa.BigInteger(), nullable=False),
        sa.Column("expected_current_version_id", sa.String(length=64), nullable=True),
        sa.Column("owner_worker_id", sa.String(length=128), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(), nullable=True),
        sa.Column("heartbeat_at", sa.DateTime(), nullable=True),
        sa.Column("next_retry_at", sa.DateTime(), nullable=True),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("error_detail_redacted", sa.Text(), nullable=True),
        sa.Column("step_state_json", sa.JSON(), nullable=False),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint(
            "status IN ('pending', 'running', 'retry_wait', 'staged', 'completed', 'failed', 'cancelled', 'dead_letter')",
            name="ck_index_jobs_status",
        ),
        sa.ForeignKeyConstraint(
            ["document_version_id"], ["document_versions.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "document_version_id", name="uq_index_job_document_version"
        ),
    )
    op.create_index(
        "ix_index_jobs_claim_expired",
        "index_jobs",
        ["status", "lease_expires_at", "created_at"],
    )
    op.create_index(
        "ix_index_jobs_claim_ready",
        "index_jobs",
        ["status", "next_retry_at", "created_at"],
    )
    op.create_index(op.f("ix_index_jobs_status"), "index_jobs", ["status"])
    op.create_table(
        "index_manifests",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("document_version_id", sa.String(length=64), nullable=False),
        sa.Column("chunk_id", sa.String(length=512), nullable=False),
        sa.Column("store_kind", sa.String(length=32), nullable=False),
        sa.Column("section_id", sa.String(length=256), nullable=False),
        sa.Column("chunk_level", sa.Integer(), nullable=False),
        sa.Column("content_hash", sa.CHAR(length=64), nullable=False),
        sa.Column("indexed_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["document_version_id"], ["document_versions.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "document_version_id",
            "store_kind",
            "chunk_id",
            name="uq_index_manifest_chunk",
        ),
    )
    op.create_index(
        op.f("ix_index_manifests_document_version_id"),
        "index_manifests",
        ["document_version_id"],
    )

    # documents 和 document_versions 互相引用。SQLite 内联创建外键，
    # PostgreSQL 等到两个表都创建后再绑定当前版本和候选版本。
    if op.get_bind().dialect.supports_alter:
        for constraint in documents.foreign_key_constraints:
            if constraint.use_alter:
                op.execute(sa.schema.AddConstraint(constraint))


def downgrade() -> None:
    if op.get_bind().dialect.supports_alter:
        op.drop_constraint(
            "fk_documents_current_version", "documents", type_="foreignkey"
        )
        op.drop_constraint(
            "fk_documents_pending_version", "documents", type_="foreignkey"
        )

    op.drop_table("index_manifests")
    op.drop_table("index_jobs")
    op.drop_table("document_cleanup_jobs")
    op.drop_table("tool_audits")
    op.drop_table("run_events")
    op.drop_table("run_checkpoints")
    op.drop_table("messages")
    op.drop_table("document_versions")
    op.drop_table("document_retirement_jobs")
    op.drop_table("runs")
    op.drop_table("model_assignments")
    op.drop_table("documents")
    op.drop_table("threads")
    op.drop_table("sql_assistant_profiles")
    op.drop_table("refresh_tokens")
    op.drop_table("model_profiles")
    op.drop_table("knowledge_bases")
    op.drop_table("capability_skill_profiles")
    op.drop_table("capability_http_tool_profiles")
    op.drop_table("worker_heartbeats")
    op.drop_table("users")
    op.drop_table("parent_chunks")
    op.drop_table("capability_state")
