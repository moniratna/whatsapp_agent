"""merge whatsapp privacy and conversation memory migrations

Revision ID: eebb98dd271f
Revises: a41d9b182c37, f21c0aa39d5b
Create Date: 2026-11-30 17:31:35.494182

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'eebb98dd271f'
down_revision: Union[str, Sequence[str], None] = ('a41d9b182c37', 'f21c0aa39d5b')
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    pass


def downgrade() -> None:
    """Downgrade schema."""
    pass
