"""Allow contacts identified by WhatsApp privacy IDs.

Revision ID: a41d9b182c37
Revises: e24a9f4c5b1d
"""
from alembic import op
import sqlalchemy as sa

revision = "a41d9b182c37"
down_revision = "e24a9f4c5b1d"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("contacts") as batch:
        batch.alter_column("phone_e164", existing_type=sa.String(32), nullable=True)
        batch.add_column(sa.Column("provider_chat_id", sa.String(256), nullable=True))
        batch.create_unique_constraint("uq_contacts_account_chat", ["provider_account_id", "provider_chat_id"])


def downgrade() -> None:
    with op.batch_alter_table("contacts") as batch:
        batch.drop_constraint("uq_contacts_account_chat", type_="unique")
        batch.drop_column("provider_chat_id")
        batch.alter_column("phone_e164", existing_type=sa.String(32), nullable=False)
