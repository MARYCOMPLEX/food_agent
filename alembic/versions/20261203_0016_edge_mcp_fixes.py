"""Add exec_window_seconds, outbox leases, and client_tool_fallback_outbox for M1/M2 fixes."""

from __future__ import annotations

from alembic import op

revision = "20261203_0016_edge_mcp_fixes"
down_revision = "20261203_0015_edge_cloud_mcp_m1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Provision schema additions for per-capability exec windows, two-phase outbox leases, and fallback execution queue."""

    op.execute(
        """
        ALTER TABLE client_tool_calls
        ADD COLUMN IF NOT EXISTS exec_window_seconds INTEGER NOT NULL DEFAULT 20
        """
    )

    op.execute(
        """
        ALTER TABLE client_tool_outbox
        ADD COLUMN IF NOT EXISTS claimed_by TEXT NULL
        """
    )
    op.execute(
        """
        ALTER TABLE client_tool_outbox
        ADD COLUMN IF NOT EXISTS lease_until TIMESTAMPTZ NULL
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_client_tool_outbox_claimable
        ON client_tool_outbox (available_at, lease_until, outbox_id)
        WHERE dispatched_at IS NULL
        """
    )

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS client_tool_fallback_outbox (
            fallback_outbox_id TEXT PRIMARY KEY,
            call_id TEXT NOT NULL UNIQUE REFERENCES client_tool_calls(call_id) ON DELETE CASCADE,
            task_id TEXT NOT NULL,
            turn_id TEXT NOT NULL,
            session_id TEXT NOT NULL,
            capability_id TEXT NOT NULL,
            schema_version TEXT NOT NULL DEFAULT '1.0',
            args_json JSONB NOT NULL DEFAULT '{}'::jsonb,
            trigger_reason TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'PENDING',
            claimed_by TEXT NULL,
            lease_until TIMESTAMPTZ NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            last_error TEXT NULL,
            available_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            completed_at TIMESTAMPTZ NULL,
            CONSTRAINT chk_client_tool_fallback_outbox_status CHECK (
                status IN ('PENDING', 'CLAIMED', 'COMPLETED', 'FAILED', 'SKIPPED')
            )
        )
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_client_tool_fallback_outbox_claimable
        ON client_tool_fallback_outbox (available_at, lease_until, fallback_outbox_id)
        WHERE status IN ('PENDING', 'CLAIMED')
        """
    )


def downgrade() -> None:
    """Revert M1/M2 fix schema additions."""

    op.execute("DROP INDEX IF EXISTS idx_client_tool_fallback_outbox_claimable")
    op.execute("DROP TABLE IF EXISTS client_tool_fallback_outbox")
    op.execute("DROP INDEX IF EXISTS idx_client_tool_outbox_claimable")
    op.execute("ALTER TABLE client_tool_outbox DROP COLUMN IF EXISTS lease_until")
    op.execute("ALTER TABLE client_tool_outbox DROP COLUMN IF EXISTS claimed_by")
    op.execute("ALTER TABLE client_tool_calls DROP COLUMN IF EXISTS exec_window_seconds")
