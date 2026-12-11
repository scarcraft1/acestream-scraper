"""What the relay set a source aside for, kept with the attempt.

After a restart the set-aside memory is seeded from stream_attempts, which only
had the outcome; the relay decides more than the outcome says (a cut while the
engine was down, a clock that looped, a viewer's report over a cut). Rows from
before keep NULL and are read from their outcome, as before. Nothing is
rewritten and the downgrade only drops the column it added.
"""
from alembic import op
import sqlalchemy as sa

revision = '20261211_1600_x88'
down_revision = '20261202_1800_x88'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('stream_attempts') as batch:
        batch.add_column(sa.Column('set_aside', sa.String(16), nullable=True))


def downgrade():
    with op.batch_alter_table('stream_attempts') as batch:
        batch.drop_column('set_aside')
