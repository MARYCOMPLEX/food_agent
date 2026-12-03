"""Provision M1 Edge-Cloud MCP tables (device auth, round checkpoints, client tool calls & outbox)."""

from __future__ import annotations

from alembic import op

revision = "20261203_0015_edge_cloud_mcp_m1"
down_revision = "20261201_0014_shared_xhs_geo"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create M1 tables cleanly without touching legacy or B3 memory outbox tables."""

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS device_sessions (
            device_id TEXT PRIMARY KEY,
            user_id UUID NOT NULL,
            client_platform TEXT NOT NULL DEFAULT 'android',
            app_version TEXT NOT NULL DEFAULT '',
            public_key_pem TEXT NOT NULL,
            token_hash TEXT NOT NULL UNIQUE,
            status TEXT NOT NULL DEFAULT 'active',
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            last_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_device_sessions_user_status ON device_sessions (user_id, status)"
    )

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS device_recovery_challenges (
            challenge_id TEXT PRIMARY KEY,
            device_id TEXT NOT NULL REFERENCES device_sessions(device_id) ON DELETE CASCADE,
            challenge_nonce TEXT NOT NULL UNIQUE,
            expires_at TIMESTAMPTZ NOT NULL,
            consumed_at TIMESTAMPTZ NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_device_recovery_challenges_active
        ON device_recovery_challenges (device_id, expires_at)
        WHERE consumed_at IS NULL
        """
    )

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS session_access_bindings (
            session_id TEXT PRIMARY KEY,
            observer_token_hash TEXT NULL,
            executor_device_id TEXT NULL REFERENCES device_sessions(device_id) ON DELETE SET NULL,
            subject_ref TEXT NOT NULL DEFAULT '',
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_session_access_bindings_observer ON session_access_bindings (observer_token_hash)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_session_access_bindings_executor ON session_access_bindings (executor_device_id)"
    )

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS research_round_checkpoints (
            task_id TEXT NOT NULL,
            turn_id TEXT NOT NULL,
            round_index INTEGER NOT NULL,
            session_id TEXT NOT NULL,
            status TEXT NOT NULL,
            plan_json JSONB NOT NULL,
            critique_json JSONB NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (task_id, turn_id, round_index),
            CONSTRAINT chk_research_round_checkpoints_status CHECK (
                status IN ('PLANNED', 'DISPATCHED', 'OBSERVED', 'ROUND_COMPLETED')
            )
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_research_round_checkpoints_session ON research_round_checkpoints (session_id, updated_at DESC)"
    )

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS research_step_observations (
            task_id TEXT NOT NULL,
            turn_id TEXT NOT NULL,
            round_index INTEGER NOT NULL,
            step_id TEXT NOT NULL,
            execution_target TEXT NOT NULL,
            call_id TEXT NULL,
            result_status TEXT NOT NULL,
            observation_json JSONB NOT NULL,
            completed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (task_id, turn_id, round_index, step_id)
        )
        """
    )

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS client_tool_calls (
            call_id TEXT PRIMARY KEY,
            idempotency_key TEXT NOT NULL UNIQUE,
            task_id TEXT NOT NULL,
            turn_id TEXT NOT NULL,
            round_index INTEGER NOT NULL,
            step_id TEXT NOT NULL,
            session_id TEXT NOT NULL,
            target_device_id TEXT NOT NULL REFERENCES device_sessions(device_id),
            capability_id TEXT NOT NULL,
            schema_version TEXT NOT NULL DEFAULT '1.0',
            args_json JSONB NOT NULL DEFAULT '{}'::jsonb,
            state TEXT NOT NULL,
            client_state_seq BIGINT NOT NULL DEFAULT 0,
            fallback_allowed BOOLEAN NOT NULL DEFAULT FALSE,
            edge_eligible BOOLEAN NOT NULL DEFAULT TRUE,
            fallback_started_at TIMESTAMPTZ NULL,
            fallback_status TEXT NULL,
            fallback_trigger_reason TEXT NULL,
            fallback_error_code TEXT NULL,
            winner_source TEXT NULL,
            result_status TEXT NULL,
            error_code TEXT NULL,
            result_json JSONB NULL,
            search_deadline_at TIMESTAMPTZ NOT NULL,
            dispatch_deadline_at TIMESTAMPTZ NOT NULL,
            dispatched_at TIMESTAMPTZ NULL,
            accept_deadline_at TIMESTAMPTZ NULL,
            accepted_at TIMESTAMPTZ NULL,
            queue_deadline_at TIMESTAMPTZ NULL,
            started_at TIMESTAMPTZ NULL,
            exec_deadline_at TIMESTAMPTZ NULL,
            user_challenge_deadline_at TIMESTAMPTZ NULL,
            last_heartbeat_at TIMESTAMPTZ NULL,
            completed_at TIMESTAMPTZ NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            CONSTRAINT chk_client_tool_calls_state CHECK (
                state IN (
                    'PENDING_DISPATCH',
                    'DISPATCHED',
                    'ACCEPTED',
                    'RUNNING',
                    'AWAITING_USER',
                    'COMPLETED',
                    'FALLBACK_COMPLETED',
                    'FAILED',
                    'CANCELLED'
                )
            ),
            CONSTRAINT chk_client_tool_calls_fallback_status CHECK (
                fallback_status IS NULL OR fallback_status IN ('IN_PROGRESS', 'COMPLETED', 'FAILED')
            )
        )
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_client_tool_calls_session_device_state
        ON client_tool_calls (session_id, target_device_id, state)
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_client_tool_calls_active_deadlines
        ON client_tool_calls (state, search_deadline_at)
        WHERE state NOT IN ('COMPLETED', 'FALLBACK_COMPLETED', 'FAILED', 'CANCELLED')
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_client_tool_calls_task_round
        ON client_tool_calls (task_id, turn_id, round_index)
        """
    )

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS client_tool_outbox (
            outbox_id TEXT PRIMARY KEY,
            call_id TEXT NOT NULL REFERENCES client_tool_calls(call_id) ON DELETE CASCADE,
            session_id TEXT NOT NULL,
            target_device_id TEXT NOT NULL,
            event_type TEXT NOT NULL DEFAULT 'client_tool_call',
            payload JSONB NOT NULL,
            idempotency_key TEXT NOT NULL UNIQUE,
            available_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            dispatched_at TIMESTAMPTZ NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            last_error TEXT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_client_tool_outbox_pending
        ON client_tool_outbox (available_at, outbox_id)
        WHERE dispatched_at IS NULL
        """
    )


def downgrade() -> None:
    """Drop M1 Edge-Cloud MCP tables in reverse dependency order."""

    op.execute("DROP INDEX IF EXISTS idx_client_tool_outbox_pending")
    op.execute("DROP TABLE IF EXISTS client_tool_outbox")
    op.execute("DROP INDEX IF EXISTS idx_client_tool_calls_task_round")
    op.execute("DROP INDEX IF EXISTS idx_client_tool_calls_active_deadlines")
    op.execute("DROP INDEX IF EXISTS idx_client_tool_calls_session_device_state")
    op.execute("DROP TABLE IF EXISTS client_tool_calls")
    op.execute("DROP TABLE IF EXISTS research_step_observations")
    op.execute("DROP INDEX IF EXISTS idx_research_round_checkpoints_session")
    op.execute("DROP TABLE IF EXISTS research_round_checkpoints")
    op.execute("DROP INDEX IF EXISTS idx_session_access_bindings_executor")
    op.execute("DROP INDEX IF EXISTS idx_session_access_bindings_observer")
    op.execute("DROP TABLE IF EXISTS session_access_bindings")
    op.execute("DROP INDEX IF EXISTS idx_device_recovery_challenges_active")
    op.execute("DROP TABLE IF EXISTS device_recovery_challenges")
    op.execute("DROP INDEX IF EXISTS idx_device_sessions_user_status")
    op.execute("DROP TABLE IF EXISTS device_sessions")
