"""The infohash an engine named for each source.

Both engines name it in every start answer. Kept, it lets a check skip the
content-id catalog lookup (which fails under load) and tells two content ids
of one broadcast apart from two broadcasts. A content id always leads to the
same infohash, so it is never rewritten with another value.
"""
from alembic import op
import sqlalchemy as sa

revision = '20261202_1800_x88'
down_revision = '20261123_1200'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('acestream_channels') as batch:
        batch.add_column(sa.Column('infohash', sa.String(40), nullable=True))
        batch.create_index('ix_acestream_channels_infohash', ['infohash'])


def downgrade():
    with op.batch_alter_table('acestream_channels') as batch:
        batch.drop_index('ix_acestream_channels_infohash')
        batch.drop_column('infohash')
