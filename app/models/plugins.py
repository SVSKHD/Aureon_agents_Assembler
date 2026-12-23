"""plugins.plugins, plugins.plugin_versions, plugins.executions (migration 0041, Phase 2).

`plugin_versions` rows are immutable once written: a database trigger refuses any UPDATE that
changes the checksum, schemas or declared behaviour (only lifecycle columns may change), and
versions are never deleted while an execution references them (FK RESTRICT), so history
survives disable/deprecate/revoke.

`executions` is the durable record of every plugin run (one row per attempt). It is the source
of every usage, reuse and zero-token metric: counters are queries over it, not best-effort
writes.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    Integer,
    LargeBinary,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

LIFECYCLE_SQL = (
    "'draft','validated','approved','active','disabled','deprecated','revoked','pending_approval'"
)
CATEGORY_SQL = (
    "'ingestion','transformation','analysis','text','reporting','research','integration','control'"
)
EXEC_STATUS_SQL = "'running','succeeded','failed','timed_out','refused','cancelled'"


class Plugin(Base):
    __tablename__ = "plugins"
    __table_args__ = (
        CheckConstraint(f"category IN ({CATEGORY_SQL})", name="category"),
        CheckConstraint(
            "creation_method IN ('builtin','imported','ai_generated')", name="creation_method"
        ),
        Index("ix_plugins_capabilities", "capabilities", postgresql_using="gin"),
        {"schema": "plugins"},
    )

    id: Mapped[str] = mapped_column(String(100), primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    description: Mapped[str] = mapped_column(Text)
    category: Mapped[str] = mapped_column(String(24))
    capabilities: Mapped[list[str]] = mapped_column(ARRAY(String(80)))
    tags: Mapped[list[str]] = mapped_column(ARRAY(String(40)), server_default=text("'{}'"))
    author: Mapped[str] = mapped_column(String(120))
    creation_method: Mapped[str] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PluginVersion(Base):
    __tablename__ = "plugin_versions"
    __table_args__ = (
        UniqueConstraint("plugin_id", "version", name="uq_plugin_versions_plugin_version"),
        CheckConstraint(f"lifecycle IN ({LIFECYCLE_SQL})", name="lifecycle"),
        CheckConstraint("length(checksum) = 64", name="checksum_len"),
        CheckConstraint("determinism IN ('deterministic','nondeterministic')", name="determinism"),
        CheckConstraint(
            "side_effect IN ('none','artifact','internal_write','external_write','stop')",
            name="side_effect",
        ),
        CheckConstraint("execution_mode IN ('inproc','worker','sandbox')", name="execution_mode"),
        CheckConstraint("trust IN ('builtin','reviewed','untrusted')", name="trust"),
        CheckConstraint("ai_usage IN ('none','optional','required')", name="ai_usage"),
        CheckConstraint("timeout_seconds BETWEEN 1 AND 900", name="timeout"),
        Index("ix_plugin_versions_lifecycle", "lifecycle"),
        {"schema": "plugins"},
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    plugin_id: Mapped[str] = mapped_column(ForeignKey("plugins.plugins.id", ondelete="RESTRICT"))
    version: Mapped[str] = mapped_column(String(32))
    # -- immutable (trigger plugins.forbid_version_mutation) --------------------------------
    checksum: Mapped[str] = mapped_column(String(64))
    input_schema: Mapped[dict[str, Any]] = mapped_column(JSONB)
    output_schema: Mapped[dict[str, Any]] = mapped_column(JSONB)
    config_schema: Mapped[dict[str, Any]] = mapped_column(JSONB)
    determinism: Mapped[str] = mapped_column(String(16))
    idempotent: Mapped[bool] = mapped_column(Boolean)
    retry_eligible: Mapped[bool] = mapped_column(Boolean)
    side_effect: Mapped[str] = mapped_column(String(16))
    execution_mode: Mapped[str] = mapped_column(String(8))
    timeout_seconds: Mapped[int] = mapped_column(SmallInteger)
    limits: Mapped[dict[str, Any]] = mapped_column(JSONB)
    permissions: Mapped[list[str]] = mapped_column(ARRAY(String(64)), server_default=text("'{}'"))
    network: Mapped[str] = mapped_column(String(16))
    filesystem: Mapped[str] = mapped_column(String(16))
    secret_refs: Mapped[list[str]] = mapped_column(ARRAY(String(64)), server_default=text("'{}'"))
    approval_required: Mapped[bool] = mapped_column(Boolean)
    trust: Mapped[str] = mapped_column(String(16))
    creation_method: Mapped[str] = mapped_column(String(16))
    source_ref: Mapped[str] = mapped_column(String(300))
    wraps: Mapped[str | None] = mapped_column(String(300))
    dependencies: Mapped[list[Any]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    test_refs: Mapped[list[str]] = mapped_column(ARRAY(String(300)), server_default=text("'{}'"))
    ai_usage: Mapped[str] = mapped_column(String(8))
    replaces_ai_purpose: Mapped[str | None] = mapped_column(String(40))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # -- mutable lifecycle ---------------------------------------------------------------------
    lifecycle: Mapped[str] = mapped_column(String(16), server_default=text("'draft'"))
    lifecycle_changed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    lifecycle_changed_by: Mapped[str] = mapped_column(String(64), server_default=text("'system'"))
    lifecycle_reason: Mapped[str | None] = mapped_column(String(300))
    # Latest test evidence recorded by the registry's validation (results, not code).
    test_evidence: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    # Phase 3 (migration 0045). closure_checksum: sha256 of a built-in handler's whole module
    # closure (set once, then immutable). Sandbox plugins: the verified bundle, its dependency
    # lockfile and the sandbox image they were validated with. policy: declared execution
    # policy extras (network hosts, pids, tmpfs...). All immutable except approval_request_id.
    closure_checksum: Mapped[str | None] = mapped_column(String(64))
    artifact_sha256: Mapped[str | None] = mapped_column(String(64))
    lockfile_sha256: Mapped[str | None] = mapped_column(String(64))
    sandbox_image: Mapped[str | None] = mapped_column(String(200))
    policy: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    approval_request_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)


class PluginArtifact(Base):
    """An immutable, content-addressed bundle of a sandbox plugin (files + manifest +
    lockfile). Never imported by the platform: only the sandbox supervisor loads it, inside
    the sandbox container (docs/platform/PHASE_3_SANDBOX_ARCHITECTURE.md)."""

    __tablename__ = "artifacts"
    __table_args__ = (
        CheckConstraint("length(sha256) = 64", name="sha_len"),
        CheckConstraint("kind IN ('bundle')", name="kind"),
        CheckConstraint("size_bytes BETWEEN 1 AND 2097152", name="size"),
        CheckConstraint("octet_length(content) = size_bytes", name="size_matches"),
        {"schema": "plugins"},
    )

    sha256: Mapped[str] = mapped_column(String(64), primary_key=True)
    kind: Mapped[str] = mapped_column(String(16), server_default=text("'bundle'"))
    content: Mapped[bytes] = mapped_column(LargeBinary)
    size_bytes: Mapped[int] = mapped_column(Integer)
    manifest: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    created_by: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PluginExecution(Base):
    __tablename__ = "executions"
    __table_args__ = (
        CheckConstraint(f"status IN ({EXEC_STATUS_SQL})", name="status"),
        UniqueConstraint("idempotency_key", name="uq_plugin_executions_idempotency_key"),
        ForeignKeyConstraint(
            ["plugin_id", "plugin_version"],
            ["plugins.plugin_versions.plugin_id", "plugins.plugin_versions.version"],
            ondelete="RESTRICT",
            name="fk_plugin_executions_version",
        ),
        Index("ix_plugin_executions_correlation", "correlation_id"),
        Index("ix_plugin_executions_run", "run_id"),
        Index("ix_plugin_executions_plugin_started", "plugin_id", "started_at"),
        Index("ix_plugin_executions_workflow", "workflow_id", "workflow_version"),
        # Retention (revision 0049): the batched cleanup never scans the whole table.
        Index(
            "ix_plugin_executions_finished",
            "finished_at",
            postgresql_where=text("finished_at IS NOT NULL"),
        ),
        CheckConstraint(
            "isolation IS NULL OR isolation IN ('inproc','runc_hardened','runsc')",
            name="isolation",
        ),
        CheckConstraint(
            "resource_source IS NULL OR resource_source IN ('rusage','cgroup','unknown')",
            name="resource_source",
        ),
        {"schema": "plugins"},
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    correlation_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    workflow_id: Mapped[str | None] = mapped_column(String(100))
    workflow_version: Mapped[int | None] = mapped_column(Integer)
    run_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("orch.tasks.id", ondelete="SET NULL")
    )
    step_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    plugin_id: Mapped[str] = mapped_column(String(100))
    plugin_version: Mapped[str] = mapped_column(String(32))
    user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    idempotency_key: Mapped[str] = mapped_column(String(200))
    attempt: Mapped[int] = mapped_column(SmallInteger, server_default=text("1"))
    status: Mapped[str] = mapped_column(String(16), server_default=text("'running'"))
    input_digest: Mapped[str] = mapped_column(String(64))
    input_refs: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    # Redacted and size-bounded copies (app/plugins/redact.py); full data never leaves the run.
    input_preview: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    config: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    output: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    output_digest: Mapped[str | None] = mapped_column(String(64))
    output_bytes: Mapped[int | None] = mapped_column(Integer)
    artifact_refs: Mapped[list[str]] = mapped_column(
        ARRAY(String(200)), server_default=text("'{}'")
    )
    side_effects: Mapped[list[Any]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    error_class: Mapped[str | None] = mapped_column(String(32))
    error_code: Mapped[str | None] = mapped_column(String(64))
    error_message: Mapped[str | None] = mapped_column(String(300))
    retry_eligible: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    resource: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    # Set at finish: no ai.usage row carries this execution id.
    python_only: Mapped[bool | None] = mapped_column(Boolean)
    ai_calls: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    # Phase 3 (migration 0045). Measurements that were not taken stay NULL (shown "unknown").
    isolation: Mapped[str | None] = mapped_column(String(16))  # inproc|runc_hardened|runsc
    worker_id: Mapped[str | None] = mapped_column(String(64))
    sandbox_id: Mapped[str | None] = mapped_column(String(80))
    fence: Mapped[int | None] = mapped_column(BigInteger)
    queued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    queue_ms: Mapped[int | None] = mapped_column(Integer)
    cpu_ms: Mapped[int | None] = mapped_column(Integer)
    peak_memory_bytes: Mapped[int | None] = mapped_column(BigInteger)
    resource_source: Mapped[str | None] = mapped_column(String(16))  # rusage|cgroup|unknown
    policy_digest: Mapped[str | None] = mapped_column(String(64))
    policy_violations: Mapped[list[Any]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    artifact_sha256: Mapped[str | None] = mapped_column(String(64))
