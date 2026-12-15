"""initial_lab_scheduler_schema

Revision ID: e6648d442b2a
Revises: 
Create Date: 2026-12-15 12:47:10.589831

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from pathlib import Path
from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'e6648d442b2a'
down_revision: Union[str, Sequence[str], None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None
def upgrade() -> None:
    schema_sql = Path(__file__).resolve().parents[2] / "sql" / "001_schema.sql"
    op.execute(schema_sql.read_text(encoding="utf-8"))


def downgrade() -> None:
    op.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")