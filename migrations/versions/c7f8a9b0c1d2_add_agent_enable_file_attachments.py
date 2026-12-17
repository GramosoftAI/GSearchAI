"""Add enable_file_attachments to agents

Revision ID: c7f8a9b0c1d2
Revises: 3b4c5d6e7f8a
Create Date: 2026-12-17 12:15:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'c7f8a9b0c1d2'
down_revision = '3b4c5d6e7f8a'
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    columns = {col['name'] for col in inspector.get_columns('agents')}
    if 'enable_file_attachments' not in columns:
        op.add_column(
            'agents',
            sa.Column(
                'enable_file_attachments',
                sa.Boolean(),
                nullable=False,
                server_default=sa.text('false'),
            ),
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    columns = {col['name'] for col in inspector.get_columns('agents')}
    if 'enable_file_attachments' in columns:
        op.drop_column('agents', 'enable_file_attachments')
