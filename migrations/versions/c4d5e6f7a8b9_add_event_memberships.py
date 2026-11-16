"""add event memberships: lead hours, registration code, team-less sessions, group grants

- events.membershipLeadHours: how many hours before validFrom the event's members
  are put in their team groups (0..168, validated by the API). Existing events get 4.
- events.registrationCodeId: the event-level onboarding code players register
  with (no team; they get one at the event). Named FK to onboardingcodes.
- event_sessions.eventTeamId becomes nullable: an individual player registered
  for the event but not in a team yet. On SQLite the batch mode rebuilds the
  table from reflection, which keeps its foreign keys (eventId, eventTeamId,
  eventLinkId) and the other columns' defaults.
- event_group_grants: the OTS group memberships an event gave a user (group name,
  IN or OUT, and whether the event added it in OTS or the user already had it).
  userId has no FK, like event_leader_sessions.userId. Allowed direction values
  are validated by the API, not by a CHECK constraint (like the other event
  direction columns).

Every step is skipped when it is already in place (databases built by create_all
and stamped).

Downgrade refuses to run, before changing anything, while event_sessions rows
without a team or event_group_grants rows exist: NOT NULL can't hold the first,
and dropping the second loses the record of which OTS memberships an event added
(they would never be removed). The error lists the counts; end the events, let
the cleanup run (or remove those rows), then run the downgrade again.

Revision ID: c4d5e6f7a8b9
Revises: f1a2b3c4d5e7
Create Date: 2026-11-16 12:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'c4d5e6f7a8b9'
down_revision = 'f1a2b3c4d5e7'
branch_labels = None
depends_on = None

FK_NAME = 'fk_events_registrationCodeId_onboardingcodes'
UQ_NAME = 'uq_event_group_grants_event_user_group_dir'
IX_NAME = 'ix_event_group_grants_userId'


def _offline():
    # Offline (--sql) mode has no connection to inspect; there the schema is
    # assumed to match the previous revision so the DDL is always emitted.
    return op.get_context().as_sql


def column_exists(table_name, column_name):
    """Check if a column exists (dialect-agnostic). Fresh inspector: it caches."""
    if _offline():
        return False
    return column_name in [c['name'] for c in sa.inspect(op.get_bind()).get_columns(table_name)]


def table_exists(table_name):
    if _offline():
        return False
    return table_name in sa.inspect(op.get_bind()).get_table_names()


def registration_fk_name():
    """Name of the FK on events.registrationCodeId, '' if unnamed, None if absent."""
    if _offline():
        return None
    for fk in sa.inspect(op.get_bind()).get_foreign_keys('events'):
        if fk['constrained_columns'] == ['registrationCodeId']:
            return fk.get('name') or ''
    return None


def session_team_nullable():
    columns = sa.inspect(op.get_bind()).get_columns('event_sessions')
    return next(c['nullable'] for c in columns if c['name'] == 'eventTeamId')


def upgrade():
    add_hours = not column_exists('events', 'membershipLeadHours')
    add_code = not column_exists('events', 'registrationCodeId')
    add_fk = registration_fk_name() is None
    if add_hours or add_code or add_fk:
        with op.batch_alter_table('events', schema=None) as batch_op:
            if add_hours:
                batch_op.add_column(sa.Column('membershipLeadHours', sa.Integer(), nullable=False,
                                              server_default='4'))
            if add_code:
                batch_op.add_column(sa.Column('registrationCodeId', sa.Integer(), nullable=True))
            if add_fk:
                batch_op.create_foreign_key(FK_NAME, 'onboardingcodes', ['registrationCodeId'], ['id'])

    if _offline() or not session_team_nullable():
        with op.batch_alter_table('event_sessions', schema=None) as batch_op:
            batch_op.alter_column('eventTeamId', existing_type=sa.Integer(), nullable=True)

    if not table_exists('event_group_grants'):
        op.create_table(
            'event_group_grants',
            sa.Column('id', sa.Integer(), nullable=False),
            sa.Column('eventId', sa.Integer(), nullable=False),
            sa.Column('userId', sa.Integer(), nullable=False),
            sa.Column('groupName', sa.String(length=255), nullable=False),
            sa.Column('direction', sa.String(length=3), nullable=False),
            sa.Column('addedInOts', sa.Boolean(), nullable=False),
            sa.Column('createdAt', sa.DateTime(), nullable=True),
            sa.ForeignKeyConstraint(['eventId'], ['events.id']),
            sa.PrimaryKeyConstraint('id'),
            sa.UniqueConstraint('eventId', 'userId', 'groupName', 'direction', name=UQ_NAME),
        )
        op.create_index(IX_NAME, 'event_group_grants', ['userId'], unique=False)


def downgrade():
    if not _offline():  # offline, ALTER ... SET NOT NULL itself fails on NULL rows
        bind = op.get_bind()
        blocking = {
            'event_sessions without a team': bind.execute(sa.text(
                'SELECT COUNT(*) FROM "event_sessions" WHERE "eventTeamId" IS NULL')).scalar(),
        }
        if table_exists('event_group_grants'):
            blocking['event_group_grants'] = bind.execute(sa.text(
                'SELECT COUNT(*) FROM "event_group_grants"')).scalar()
        if any(blocking.values()):
            found = ', '.join(f'{what}: {count}' for what, count in blocking.items() if count)
            raise RuntimeError(
                f'Cannot downgrade {revision}: event membership rows exist ({found}). '
                'event_sessions.eventTeamId becomes NOT NULL again and event_group_grants records '
                'which OTS group memberships events added. End those events and let the cleanup run, '
                'or remove these rows, then run the downgrade again. Nothing was changed.'
            )

    if table_exists('event_group_grants') or _offline():
        op.drop_index(IX_NAME, table_name='event_group_grants')
        op.drop_table('event_group_grants')

    if _offline() or session_team_nullable():
        with op.batch_alter_table('event_sessions', schema=None) as batch_op:
            batch_op.alter_column('eventTeamId', existing_type=sa.Integer(), nullable=False)

    fk_name = FK_NAME if _offline() else registration_fk_name()
    drop_code = column_exists('events', 'registrationCodeId') or _offline()
    drop_hours = column_exists('events', 'membershipLeadHours') or _offline()
    if fk_name is not None or drop_code or drop_hours:
        with op.batch_alter_table('events', schema=None) as batch_op:
            if fk_name:
                batch_op.drop_constraint(fk_name, type_='foreignkey')
            # An unnamed FK (SQLite create_all) goes away with the batch table rebuild.
            if drop_code:
                batch_op.drop_column('registrationCodeId')
            if drop_hours:
                batch_op.drop_column('membershipLeadHours')
