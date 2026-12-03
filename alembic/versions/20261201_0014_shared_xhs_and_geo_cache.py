"""Provision cross-user XHS raw corpus pool and persistent geospatial direct-serve tables."""

from __future__ import annotations

from alembic import op

revision = "20261201_0014_shared_xhs_geo"
down_revision = "20261123_0013_runtime_corpus"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create shared_xhs_notes, shared_xhs_search_pools, shared_geo_places, and shared_geo_routes."""

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS shared_xhs_notes (
            note_id TEXT PRIMARY KEY,
            city TEXT NOT NULL DEFAULT '',
            title TEXT NOT NULL DEFAULT '',
            note_payload JSONB NOT NULL DEFAULT '{}'::jsonb,
            comments_payload JSONB NOT NULL DEFAULT '[]'::jsonb,
            comment_count INTEGER NOT NULL DEFAULT 0,
            has_details BOOLEAN NOT NULL DEFAULT FALSE,
            has_comments BOOLEAN NOT NULL DEFAULT FALSE,
            hit_count INTEGER NOT NULL DEFAULT 0,
            fetched_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_shared_xhs_notes_city_updated ON shared_xhs_notes (city, updated_at DESC)"
    )

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS shared_xhs_search_pools (
            pool_key TEXT PRIMARY KEY,
            city TEXT NOT NULL DEFAULT '',
            district TEXT NOT NULL DEFAULT '',
            topic_scope TEXT NOT NULL DEFAULT '',
            raw_queries JSONB NOT NULL DEFAULT '[]'::jsonb,
            note_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
            note_count INTEGER NOT NULL DEFAULT 0,
            total_comments INTEGER NOT NULL DEFAULT 0,
            hit_count INTEGER NOT NULL DEFAULT 0,
            fetched_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_shared_xhs_pools_city_scope ON shared_xhs_search_pools (city, topic_scope, updated_at DESC)"
    )

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS shared_geo_places (
            place_key TEXT PRIMARY KEY,
            city TEXT NOT NULL DEFAULT '',
            query_text TEXT NOT NULL DEFAULT '',
            canonical_name TEXT NOT NULL DEFAULT '',
            poi_id TEXT,
            longitude DOUBLE PRECISION NOT NULL,
            latitude DOUBLE PRECISION NOT NULL,
            coordinate_system TEXT NOT NULL DEFAULT 'GCJ-02',
            address TEXT NOT NULL DEFAULT '',
            district TEXT NOT NULL DEFAULT '',
            business_area TEXT NOT NULL DEFAULT '',
            category TEXT NOT NULL DEFAULT '',
            opening_hours TEXT,
            rating DOUBLE PRECISION,
            response_payload JSONB NOT NULL DEFAULT '{}'::jsonb,
            source_provider TEXT NOT NULL DEFAULT 'gd_mcp',
            hit_count INTEGER NOT NULL DEFAULT 0,
            fetched_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_shared_geo_places_city_name ON shared_geo_places (city, canonical_name)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_shared_geo_places_poi_id ON shared_geo_places (poi_id)"
    )

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS shared_geo_routes (
            cache_key TEXT PRIMARY KEY,
            operation TEXT NOT NULL,
            city TEXT NOT NULL DEFAULT '',
            mode TEXT NOT NULL DEFAULT '',
            origin_sig TEXT NOT NULL DEFAULT '',
            dest_sig TEXT NOT NULL DEFAULT '',
            time_band TEXT NOT NULL DEFAULT 'all',
            response_payload JSONB NOT NULL DEFAULT '{}'::jsonb,
            ttl_seconds INTEGER NOT NULL DEFAULT 1209600,
            hit_count INTEGER NOT NULL DEFAULT 0,
            fetched_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            expires_at TIMESTAMPTZ NOT NULL
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_shared_geo_routes_op_exp ON shared_geo_routes (operation, expires_at DESC)"
    )


def downgrade() -> None:
    """Drop shared XHS corpus pool and geospatial direct-serve tables."""

    op.execute("DROP INDEX IF EXISTS idx_shared_geo_routes_op_exp")
    op.execute("DROP TABLE IF EXISTS shared_geo_routes")
    op.execute("DROP INDEX IF EXISTS idx_shared_geo_places_poi_id")
    op.execute("DROP INDEX IF EXISTS idx_shared_geo_places_city_name")
    op.execute("DROP TABLE IF EXISTS shared_geo_places")
    op.execute("DROP INDEX IF EXISTS idx_shared_xhs_pools_city_scope")
    op.execute("DROP TABLE IF EXISTS shared_xhs_search_pools")
    op.execute("DROP INDEX IF EXISTS idx_shared_xhs_notes_city_updated")
    op.execute("DROP TABLE IF EXISTS shared_xhs_notes")


__all__ = ["down_revision", "revision", "upgrade", "downgrade"]
