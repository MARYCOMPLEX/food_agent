"""Adopt llm_configs, mcp_services, and session_evidence_corpus into Alembic authority."""

from __future__ import annotations

from alembic import op

revision = "20261123_0013_runtime_corpus"
down_revision = "20260905_0012_b1_source_batches"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Idempotently provision runtime configuration and session evidence corpus tables."""

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS llm_configs (
            model_id TEXT PRIMARY KEY,
            model_name TEXT NOT NULL,
            display_name TEXT NOT NULL,
            provider TEXT NOT NULL DEFAULT 'OpenAI',
            base_url TEXT NOT NULL,
            api_key TEXT NOT NULL,
            temperature DOUBLE PRECISION NOT NULL DEFAULT 0.2,
            max_tokens INTEGER NOT NULL DEFAULT 1024,
            reasoning_effort TEXT,
            is_default BOOLEAN NOT NULL DEFAULT FALSE,
            is_user_selectable BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_llm_configs_model_name ON llm_configs (model_name)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_llm_configs_is_default ON llm_configs (is_default)"
    )

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS mcp_services (
            service_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            base_url TEXT NOT NULL,
            mcp_url TEXT,
            protocol TEXT NOT NULL DEFAULT 'http+mcp',
            channels JSONB NOT NULL DEFAULT '[]'::jsonb,
            capabilities JSONB NOT NULL DEFAULT '[]'::jsonb,
            auth_ref TEXT,
            timeout_seconds DOUBLE PRECISION NOT NULL DEFAULT 30.0,
            enabled BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_mcp_services_enabled ON mcp_services (enabled)"
    )

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS session_evidence_corpus (
            session_id TEXT PRIMARY KEY,
            target_city TEXT NOT NULL DEFAULT '',
            target_district TEXT NOT NULL DEFAULT '',
            turn_queries JSONB NOT NULL DEFAULT '[]'::jsonb,
            notes JSONB NOT NULL DEFAULT '[]'::jsonb,
            comments JSONB NOT NULL DEFAULT '[]'::jsonb,
            candidates JSONB NOT NULL DEFAULT '[]'::jsonb,
            profiles JSONB NOT NULL DEFAULT '{}'::jsonb,
            recommendations JSONB NOT NULL DEFAULT '{}'::jsonb,
            controversies JSONB NOT NULL DEFAULT '[]'::jsonb,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_session_evidence_corpus_updated_at ON session_evidence_corpus (updated_at DESC)"
    )


def downgrade() -> None:
    """Drop indexes and tables added in 20261123_0013_runtime_corpus."""

    op.execute("DROP INDEX IF EXISTS idx_session_evidence_corpus_updated_at")
    op.execute("DROP TABLE IF EXISTS session_evidence_corpus")
    op.execute("DROP INDEX IF EXISTS idx_mcp_services_enabled")
    op.execute("DROP TABLE IF EXISTS mcp_services")
    op.execute("DROP INDEX IF EXISTS idx_llm_configs_is_default")
    op.execute("DROP INDEX IF EXISTS idx_llm_configs_model_name")
    op.execute("DROP TABLE IF EXISTS llm_configs")


__all__ = ["down_revision", "revision", "upgrade", "downgrade"]
