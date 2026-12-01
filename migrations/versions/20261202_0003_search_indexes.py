"""Search: chunk context, full-text column and the HNSW + GIN indexes.

* ``context`` holds the document title and heading path. Both retrievers see
  it: dense search through the embedding input, keyword search through ``tsv``.
* ``tsv`` is a generated column, so it can never drift from the text.
* HNSW uses cosine distance, matching normalised sentence embeddings.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-02
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("chunks", sa.Column("context", sa.Text(), server_default="", nullable=False))
    # Backfill chunks ingested before this migration.
    op.execute(
        """
        UPDATE chunks c
        SET context = concat_ws(E'\\n', d.title, array_to_string(c.heading_path, ' > '))
        FROM documents d
        WHERE d.id = c.document_id
        """
    )
    op.execute(
        """
        ALTER TABLE chunks ADD COLUMN tsv tsvector
        GENERATED ALWAYS AS (to_tsvector('english', context || ' ' || text)) STORED
        """
    )
    op.execute("CREATE INDEX ix_chunks_tsv ON chunks USING gin (tsv)")
    op.execute(
        "CREATE INDEX ix_chunks_embedding_hnsw ON chunks "
        "USING hnsw (embedding vector_cosine_ops) WITH (m = 16, ef_construction = 64)"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_chunks_embedding_hnsw")
    op.execute("DROP INDEX IF EXISTS ix_chunks_tsv")
    op.drop_column("chunks", "tsv")
    op.drop_column("chunks", "context")
