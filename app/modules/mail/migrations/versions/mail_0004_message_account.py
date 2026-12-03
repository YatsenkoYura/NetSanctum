"""Remember which mailbox a message came from, and which ones were deleted.

Revision ID: mail_0004
Revises: mail_0003
"""

import sqlalchemy as sa

from alembic import op

revision = "mail_0004"
down_revision = "mail_0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("mail_messages", sa.Column("account_id", sa.Integer(), nullable=True))
    op.create_foreign_key(
        "fk_mail_messages_account_id",
        "mail_messages",
        "mail_accounts",
        ["account_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index("ix_mail_messages_account_id", "mail_messages", ["account_id"])
    op.create_table(
        "mail_deleted_messages",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=True),
        sa.Column("message_id", sa.String(length=256), nullable=False),
        sa.ForeignKeyConstraint(["account_id"], ["mail_accounts.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_mail_deleted_messages_lookup", "mail_deleted_messages", ["user_id", "message_id"])


def downgrade() -> None:
    op.drop_table("mail_deleted_messages")
    op.drop_index("ix_mail_messages_account_id", table_name="mail_messages")
    op.drop_constraint("fk_mail_messages_account_id", "mail_messages", type_="foreignkey")
    op.drop_column("mail_messages", "account_id")
