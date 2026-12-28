"""Add one table for the office templates (ADR-239) without touching existing data."""

import logging

from alembic import op
from sqlalchemy import text

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None
logger = logging.getLogger(__name__)

TEMPLATE_DDL = """
CREATE TABLE assistant.office_templates (
    kind text NOT NULL CHECK (kind IN ('word','writing','sheet','deck')),
    id text NOT NULL CHECK (id ~ '^[a-z0-9-]{2,60}$'),
    origin text NOT NULL CHECK (origin IN ('bundled','user')),
    body jsonb NOT NULL CHECK (jsonb_typeof(body) = 'object'
        AND body->>'id' = id AND octet_length(body::text) <= 262144),
    editions text[] NOT NULL CHECK (cardinality(editions) BETWEEN 1 AND 2
        AND editions <@ ARRAY['ca_nhan','hanh_chinh']),
    sha256 text NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (kind, id, origin)
);
COMMENT ON TABLE assistant.office_templates IS
    'Copy of the templates in configs/ (origin bundled) and templates the owner added (origin user).';
REVOKE ALL ON assistant.office_templates FROM local_assistant_app;
GRANT SELECT, INSERT, DELETE ON assistant.office_templates TO local_assistant_app;
GRANT UPDATE (body, editions, sha256, updated_at) ON assistant.office_templates TO local_assistant_app;
"""


def upgrade():
    """Create the table with bounded lock time and explicit grants."""
    op.execute(text("SET LOCAL lock_timeout='5s'"))
    op.execute(text("SET LOCAL statement_timeout='30s'"))
    op.execute(text(TEMPLATE_DDL))
    logger.info("office_templates_schema_upgraded revision=0007")


def downgrade():
    """Drop the copy; templates the owner added must be exported and removed first."""
    op.execute(
        text("""
    DO $$ BEGIN
      IF EXISTS (SELECT 1 FROM assistant.office_templates WHERE origin='user') THEN
        RAISE EXCEPTION 'Export and remove the added office templates before the downgrade';
      END IF;
    END $$;
    DROP TABLE assistant.office_templates;
    """)
    )
    logger.info("office_templates_schema_downgraded revision=0006")
