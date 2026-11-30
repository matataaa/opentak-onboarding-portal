"""
Tests for applying event team colours to ATAK devices via OTS device profiles
"""
from datetime import datetime, timedelta

import pytest

from app.extensions import scheduler
from app.models import (
    db as _db, EventLeaderSessionModel, EventModel, EventLinkModel, EventSessionModel, EventTeamLeaderModel,
    EventTeamModel, GroupUserAssociation, OTSGroupModel, OnboardingCodeModel, SystemSettingsModel, UserModel,
)
from app.services import event_team_colors as etc
from app import jobs


class FakeOTS:
    """Stand-in for OTSClient holding EUDs and device profiles in memory."""

    def __init__(self, euds=(), profiles=None):
        self.euds = list(euds)
        self.profiles = dict(profiles or {})  # (key, uid) -> value
        self.created = []
        self.deleted = []
        self.fail_uids = set()
        self.profile_reads = 0
        self.fail_deactivate = False
        self.fail_delete = False
        self.fail_euds = False
        self.fail_profile_delete = False

    def get_euds(self, page=None, per_page=None, username=None, sort_by=None):
        if self.fail_euds:
            raise Exception('euds down')
        euds = [e for e in self.euds if username is None or e['username'] == username]
        return {'response': {'results': euds, 'total_pages': 1}}

    def get_device_profiles(self, page=None, per_page=None, preference_key=None):
        if self.fail_euds:
            raise Exception('profiles down')
        self.profile_reads += 1
        results = [
            {'preference_key': k, 'eud_uid': uid, 'preference_value': v}
            for (k, uid), v in self.profiles.items() if k == preference_key
        ]
        return {'response': {'results': results, 'total_pages': 1}}

    def get_all_pages(self, fetch, per_page=100, **filters):
        return fetch(page=1, per_page=per_page, **filters)

    def create_device_profile(self, key, value, value_class, enrollment=False, connection=True,
                              active=True, tool=None, eud_uid=None):
        if eud_uid in self.fail_uids:
            raise Exception('boom')
        self.created.append((key, value, eud_uid))
        self.profiles[(key, eud_uid)] = value

    def delete_device_profile(self, key, eud_uid):
        if not eud_uid:
            raise ValueError("eud_uid is required to delete a device profile")
        if self.fail_profile_delete:
            raise Exception('profile delete failed')
        self.deleted.append((key, eud_uid))
        del self.profiles[(key, eud_uid)]

    def deactivate_user(self, username):
        if self.fail_deactivate:
            raise Exception('deactivate failed')
        self.deactivated = getattr(self, 'deactivated', []) + [username]

    def delete_user(self, username):
        if self.fail_delete:
            raise Exception('delete failed')
        self.removed_users = getattr(self, 'removed_users', []) + [username]


@pytest.fixture
def ots(monkeypatch):
    fake = FakeOTS()
    monkeypatch.setattr(etc, 'otsClient', fake)
    monkeypatch.setattr(jobs, 'otsClient', fake)
    return fake


@pytest.fixture
def events_enabled(monkeypatch):
    monkeypatch.setattr(SystemSettingsModel, 'get_setting',
                        staticmethod(lambda key, default=None: True))


TABLES = (EventTeamLeaderModel, EventLeaderSessionModel, EventSessionModel, EventLinkModel, EventModel, EventTeamModel,
          GroupUserAssociation, OTSGroupModel, OnboardingCodeModel, UserModel)


def _pks(model):
    col = list(model.__table__.primary_key.columns)
    return set(_db.session.query(*col).all())


@pytest.fixture
def data(app):
    """Test data (jobs commit); only rows created during the test are removed."""
    with app.app_context():
        before = {m: _pks(m) for m in TABLES}
        yield _db
        _db.session.rollback()
        for m in TABLES:
            cols = list(m.__table__.primary_key.columns)
            for pk in _pks(m) - before[m]:
                m.query.filter(*[c == v for c, v in zip(cols, pk)]).delete(synchronize_session=False)
        _db.session.commit()


def make_event(db, active=True, start=-1, end=1, mode='shared'):
    now = datetime.now()
    event = EventModel(name='zz_event', active=active, playerAccessMode=mode,
                       validFrom=now + timedelta(hours=start) if start is not None else None,
                       validUntil=now + timedelta(hours=end) if end is not None else None)
    db.session.add(event)
    db.session.flush()
    return event


def make_team(db, name='zz_red', color='Red', leader=None):
    team = EventTeamModel(name=name, color=color, leaderUserId=leader.id if leader else None)
    db.session.add(team)
    db.session.flush()
    return team


def make_user(db, username):
    user = UserModel(username=username)
    db.session.add(user)
    db.session.flush()
    return user


def make_session(db, event, team, username, mode='shared', expires=None):
    s = EventSessionModel(eventId=event.id, eventTeamId=team.id, otsUsername=username,
                          mode=mode, expiresAt=expires)
    db.session.add(s)
    db.session.flush()
    return s


def eud(uid, username):
    return {'uid': uid, 'username': username}


def test_shared_session_gets_colour_and_role(data, ots, events_enabled):
    event = make_event(data)
    team = make_team(data)
    make_session(data, event, team, 'evt1_t1')
    ots.euds = [eud('u1', 'evt1_t1')]
    etc.sync_event_team_colors()
    assert ots.profiles == {('locationTeam', 'u1'): 'Red', ('atakRoleType', 'u1'): 'Team Member'}


def test_desired_state_shared_leader_individual(data):
    event = make_event(data)
    leader = make_user(data, 'zz_leader')
    team = make_team(data, color='Blue', leader=leader)
    make_session(data, event, team, 'shared_acc', mode='shared')
    make_session(data, event, team, 'zz_player', mode='individual')
    make_session(data, event, team, 'closed_acc').closedAt = datetime.now()
    data.session.add(EventLinkModel(eventId=event.id, eventTeamId=team.id, role='leader', tokenHash='h1'))
    data.session.flush()
    desired = etc._build_desired_state([event])
    assert desired == {'shared_acc': ('Blue', 'Team Member'), 'zz_player': ('Blue', 'Team Member'),
                       'zz_leader': ('Blue', 'Team Lead')}


def test_leader_without_leader_link_gets_nothing(data):
    event = make_event(data)
    leader = make_user(data, 'zz_leader')
    make_team(data, leader=leader)
    assert etc._build_desired_state([event]) == {}


def test_no_write_when_state_matches(data, ots, events_enabled):
    event = make_event(data)
    make_session(data, event, make_team(data), 'evt1_t1')
    ots.euds = [eud('u1', 'evt1_t1')]
    ots.profiles = {('locationTeam', 'u1'): 'Red', ('atakRoleType', 'u1'): 'Team Member'}
    etc.sync_event_team_colors()
    assert ots.created == [] and ots.deleted == []


def test_write_on_colour_change(data, ots, events_enabled):
    event = make_event(data)
    make_session(data, event, make_team(data, color='Green'), 'evt1_t1')
    ots.euds = [eud('u1', 'evt1_t1')]
    ots.profiles = {('locationTeam', 'u1'): 'Red', ('atakRoleType', 'u1'): 'Team Member'}
    etc.sync_event_team_colors()
    assert ots.created == [('locationTeam', 'Green', 'u1')]


def test_group_member_outside_session_gets_nothing(data, ots, events_enabled):
    event = make_event(data)
    team = make_team(data)
    group = OTSGroupModel(name='zz_group')
    data.session.add(group)
    data.session.flush()
    team.otsGroupId = group.id
    member = make_user(data, 'zz_selfservice')
    data.session.add(GroupUserAssociation(group_id=group.id, user_id=member.id))
    make_session(data, event, team, 'evt1_t1')
    data.session.flush()
    ots.euds = [eud('u2', 'zz_selfservice')]
    etc.sync_event_team_colors()
    assert ots.created == [] and ots.profiles == {}


def test_empty_uid_is_skipped(data, ots, events_enabled):
    event = make_event(data)
    make_session(data, event, make_team(data), 'evt1_t1')
    ots.euds = [eud('', 'evt1_t1'), eud(None, 'evt1_t1')]
    etc.sync_event_team_colors()
    assert ots.created == []


def test_one_failing_eud_does_not_stop_others(data, ots, events_enabled):
    event = make_event(data)
    make_session(data, event, make_team(data), 'evt1_t1')
    ots.euds = [eud('bad', 'evt1_t1'), eud('good', 'evt1_t1')]
    ots.fail_uids = {'bad'}
    etc.sync_event_team_colors()
    assert ('locationTeam', 'good') in ots.profiles and ('locationTeam', 'bad') not in ots.profiles


def test_no_ots_calls_when_disabled_or_no_open_event(data, ots, monkeypatch):
    calls = []
    monkeypatch.setattr(ots, 'get_euds', lambda *a, **k: calls.append(1) or {'response': {'results': []}})
    event = make_event(data)
    make_session(data, event, make_team(data), 'evt1_t1')
    monkeypatch.setattr(SystemSettingsModel, 'get_setting', staticmethod(lambda k, d=None: False))
    etc.sync_event_team_colors()
    assert calls == []
    # positive control: enabled and open event makes the stub get called
    monkeypatch.setattr(SystemSettingsModel, 'get_setting', staticmethod(lambda k, d=None: True))
    etc.sync_event_team_colors()
    assert calls == [1]
    calls.clear()
    # inactive event, and an event that ended more than 24h ago: no calls
    event.active = False
    etc.sync_event_team_colors()
    event.active = True
    event.validUntil = datetime.now() - timedelta(hours=25)
    event.validFrom = None
    data.session.flush()
    etc.sync_event_team_colors()
    assert calls == []


def test_leader_cleanup_runs_for_24h_after_event_end(data, ots, events_enabled):
    event = make_event(data, start=-30, end=-2)
    leader = make_user(data, 'zz_leader')
    make_team(data, leader=leader)
    ots.euds = [eud('L', 'zz_leader')]
    ots.profiles = {('locationTeam', 'L'): 'Red', ('atakRoleType', 'L'): 'Team Member'}
    etc.sync_event_team_colors()
    assert ots.profiles == {}


def test_no_leader_cleanup_after_24h(data, ots, events_enabled):
    make_event(data, start=-60, end=-30)
    leader = make_user(data, 'zz_leader')
    make_team(data, leader=leader)
    ots.euds = [eud('L', 'zz_leader')]
    ots.profiles = {('locationTeam', 'L'): 'Red', ('atakRoleType', 'L'): 'Team Member'}
    etc.sync_event_team_colors()
    assert len(ots.profiles) == 2


def test_leader_removal_only_deletes_expected_values(data, ots, events_enabled):
    event = make_event(data)
    leader = make_user(data, 'zz_leader')
    team = make_team(data, leader=leader)
    make_session(data, event, team, 'evt1_t1')
    ots.euds = [eud('L1', 'zz_leader'), eud('L2', 'zz_leader')]
    ots.profiles = {
        ('locationTeam', 'L1'): 'Red', ('atakRoleType', 'L1'): 'Team Member',
        ('locationTeam', 'L2'): 'Blue', ('atakRoleType', 'L2'): 'Medic',
    }
    etc.sync_event_team_colors()
    assert ots.profiles == {('locationTeam', 'L2'): 'Blue', ('atakRoleType', 'L2'): 'Medic'}


def test_leader_account_keeps_hand_set_roles_it_was_never_given(data, ots, events_enabled):
    """Shared leader accounts can be real logins: only the roles written for them are removed."""
    make_event(data, start=-30, end=-2)
    leader, hq_leader = make_user(data, 'zz_leader'), make_user(data, 'zz_hqleader')
    make_team(data, leader=leader)
    hq_team = make_team(data, name='zz_hq', color='Blue', leader=hq_leader)
    make_event(data, start=-30, end=-3).organizerTeamId = hq_team.id
    data.session.flush()
    ots.euds = [eud('L1', 'zz_leader'), eud('L2', 'zz_leader'), eud('L3', 'zz_leader'),
                eud('H1', 'zz_hqleader'), eud('H2', 'zz_hqleader')]
    ots.profiles = {
        ('atakRoleType', 'L1'): 'HQ',           # hand-set: this account is never HQ
        ('atakRoleType', 'L2'): 'Team Member',  # written by the previous version
        ('atakRoleType', 'L3'): 'Team Lead',    # written by this version
        ('atakRoleType', 'H1'): 'HQ',           # written by this version (organizer team)
        ('atakRoleType', 'H2'): 'Team Lead',    # hand-set: an HQ leader is written HQ
    }
    etc.sync_event_team_colors()
    assert ots.profiles == {('atakRoleType', 'L1'): 'HQ', ('atakRoleType', 'H2'): 'Team Lead'}


def test_invalid_team_colour_is_skipped(data):
    event = make_event(data)
    make_session(data, event, make_team(data, color='Chartreuse'), 'evt1_t1')
    assert etc._build_desired_state([event]) == {}


def test_real_delete_device_profile_requires_uid():
    from app.ots import OTSClient
    client = OTSClient('http://localhost:8080', 'u', 'p')
    for uid in ('', None):
        with pytest.raises(ValueError):
            client.delete_device_profile('locationTeam', uid)


def test_close_job_removes_profiles_and_keeps_individual_account(data, ots, app, monkeypatch):
    monkeypatch.setattr(scheduler, 'app', app, raising=False)
    event = make_event(data, end=-0.5)
    team = make_team(data)
    past = datetime.now() - timedelta(minutes=1)
    make_session(data, event, team, 'shared_acc', mode='shared', expires=past)
    make_session(data, event, team, 'zz_player', mode='individual', expires=past)
    data.session.commit()
    ots.euds = [eud('s1', 'shared_acc'), eud('p1', 'zz_player')]
    ots.profiles = {(k, u): v for u in ('s1', 'p1')
                    for k, v in (('locationTeam', 'Red'), ('atakRoleType', 'Team Member'))}
    jobs.close_expired_event_sessions()
    assert ots.profiles == {}
    assert getattr(ots, 'deactivated', []) == ['shared_acc']
    assert getattr(ots, 'removed_users', []) == []
    assert all(s.closedAt for s in EventSessionModel.query.filter_by(eventId=event.id))


def test_close_job_reads_profiles_once(data, ots, app, monkeypatch):
    monkeypatch.setattr(scheduler, 'app', app, raising=False)
    event = make_event(data, end=-0.5)
    team = make_team(data)
    past = datetime.now() - timedelta(minutes=1)
    for i in range(5):
        make_session(data, event, team, f'zz_p{i}', mode='individual', expires=past)
    data.session.commit()
    ots.euds = [eud(f'p{i}', f'zz_p{i}') for i in range(5)]
    ots.profiles = {(k, f'p{i}'): v for i in range(5)
                    for k, v in (('locationTeam', 'Red'), ('atakRoleType', 'Team Member'))}
    jobs.close_expired_event_sessions()
    assert ots.profiles == {}
    assert ots.profile_reads == 2  # one per managed key, not per session


def test_record_event_registration(data):
    from app.api_v1.events import record_event_registration
    event = make_event(data, mode='individual')
    team = make_team(data)
    code = OnboardingCodeModel(name='zz_code', onboardingCode='zzcode')
    data.session.add(code)
    data.session.flush()
    data.session.add(EventLinkModel(eventId=event.id, eventTeamId=team.id, role='player',
                                    tokenHash='h2', onboardingCodeId=code.id))
    data.session.flush()
    record_event_registration('zz_new', code)
    s = EventSessionModel.query.filter_by(otsUsername='zz_new').one()
    assert (s.otsUsername, s.mode, s.eventTeamId, s.expiresAt) == ('zz_new', 'individual', team.id, event.validUntil)

    other = OnboardingCodeModel(name='zz_other', onboardingCode='zzother')
    data.session.add(other)
    data.session.flush()
    record_event_registration('zz_x', other)
    assert EventSessionModel.query.filter_by(otsUsername='zz_x').count() == 0


def _registration_setup(data, **event_kwargs):
    event = make_event(data, mode=event_kwargs.pop('mode', 'individual'), **event_kwargs)
    team = make_team(data)
    code = OnboardingCodeModel(name='zz_code', onboardingCode='zzcode')
    data.session.add(code)
    data.session.flush()
    data.session.add(EventLinkModel(eventId=event.id, eventTeamId=team.id, role='player',
                                    tokenHash='h3', onboardingCodeId=code.id))
    data.session.flush()
    return event, code


def _recorded(username):
    return EventSessionModel.query.filter_by(otsUsername=username).count()


def test_record_skips_inactive_ended_and_shared_events(data):
    from app.api_v1.events import record_event_registration
    cases = [dict(active=False), dict(start=-30, end=-2), dict(mode='shared')]
    for i, kwargs in enumerate(cases):
        _, code = _registration_setup(data, **kwargs)
        record_event_registration(f'zz_case{i}', code)
        assert _recorded(f'zz_case{i}') == 0
        data.session.rollback()


def test_record_allows_registration_before_event_start(data):
    from app.api_v1.events import record_event_registration
    _, code = _registration_setup(data, start=48, end=72)
    record_event_registration('zz_early', code)
    assert _recorded('zz_early') == 1


def test_record_never_raises(data, monkeypatch):
    from app.api_v1 import events
    _, code = _registration_setup(data)
    monkeypatch.setattr(events, 'EventSessionModel', None)
    events.record_event_registration('zz_boom', code)


def _expiring(data, ots, app, monkeypatch, mode='shared', ago=timedelta(minutes=1)):
    monkeypatch.setattr(scheduler, 'app', app, raising=False)
    event = make_event(data, end=-0.5)
    team = make_team(data)
    session = make_session(data, event, team, 'zz_acc', mode=mode, expires=datetime.now() - ago)
    data.session.commit()
    ots.euds = [eud('a1', 'zz_acc')]
    ots.profiles = {('locationTeam', 'a1'): 'Red', ('atakRoleType', 'a1'): 'Team Member'}
    return session


def test_close_job_retries_after_deactivate_failure(data, ots, app, monkeypatch):
    session = _expiring(data, ots, app, monkeypatch)
    ots.fail_deactivate = True
    jobs.close_expired_event_sessions()
    data.session.expire_all()
    assert EventSessionModel.query.get(session.id).closedAt is None
    ots.fail_deactivate = False
    data.session.expire_all()  # the job commits through its own app-context session
    jobs.close_expired_event_sessions()
    data.session.expire_all()
    closed = EventSessionModel.query.get(session.id)
    assert closed.closedAt is not None and closed.closeReason == 'expired'
    assert ots.deactivated == ['zz_acc']


def test_close_job_profile_read_failure_deactivates_and_retries(data, ots, app, monkeypatch):
    session = _expiring(data, ots, app, monkeypatch)
    ots.fail_euds = True
    jobs.close_expired_event_sessions()
    data.session.expire_all()
    assert EventSessionModel.query.get(session.id).closedAt is None
    assert ots.deactivated == ['zz_acc']


def test_close_job_individual_with_colours_ok_closes_without_account_call(data, ots, app, monkeypatch):
    session = _expiring(data, ots, app, monkeypatch, mode='individual')
    jobs.close_expired_event_sessions()
    data.session.expire_all()
    closed = EventSessionModel.query.get(session.id)
    assert closed.closedAt is not None and closed.closeReason == 'expired'
    assert getattr(ots, 'deactivated', []) == [] and getattr(ots, 'removed_users', []) == []


def test_close_job_gives_up_after_seven_days(data, ots, app, monkeypatch):
    session = _expiring(data, ots, app, monkeypatch, ago=timedelta(days=8))
    ots.fail_deactivate = True
    jobs.close_expired_event_sessions()
    data.session.expire_all()
    closed = EventSessionModel.query.get(session.id)
    assert closed.closedAt is not None
    assert closed.closeReason == 'expired (OTS cleanup failed)'


def test_close_job_profile_delete_failure_deactivates_and_keeps_session(data, ots, app, monkeypatch):
    session = _expiring(data, ots, app, monkeypatch)
    ots.fail_profile_delete = True
    jobs.close_expired_event_sessions()
    data.session.expire_all()
    assert EventSessionModel.query.get(session.id).closedAt is None
    assert ots.deactivated == ['zz_acc']
    ots.fail_profile_delete = False
    jobs.close_expired_event_sessions()
    data.session.expire_all()
    assert EventSessionModel.query.get(session.id).closedAt is not None
    assert 'zz_acc' in ots.deactivated


def test_close_job_colour_removal_raising_deactivates_and_keeps_session(data, ots, app, monkeypatch):
    session = _expiring(data, ots, app, monkeypatch)

    def boom(*args, **kwargs):
        raise Exception('removal exploded')

    monkeypatch.setattr(jobs, 'remove_event_colors_for_username', boom)
    jobs.close_expired_event_sessions()
    data.session.expire_all()
    assert EventSessionModel.query.get(session.id).closedAt is None
    assert ots.deactivated == ['zz_acc'] and getattr(ots, 'removed_users', []) == []


def test_close_job_delete_policy_deletes_once(data, ots, app, monkeypatch):
    session = _expiring(data, ots, app, monkeypatch)
    EventModel.query.filter_by(id=session.eventId).update({'accountCleanup': 'delete'})
    data.session.commit()
    jobs.close_expired_event_sessions()
    jobs.close_expired_event_sessions()
    data.session.expire_all()
    assert EventSessionModel.query.get(session.id).closedAt is not None
    assert ots.removed_users == ['zz_acc'] and getattr(ots, 'deactivated', []) == []


# ---- personal leaders and individual players -----------------------------------------
_link_seq = iter(range(10 ** 6))


def designate(db, event, team, user):
    """A valid admin designation (the team takes part in the event through a link)."""
    db.session.add(EventLinkModel(eventId=event.id, eventTeamId=team.id, role='player',
                                  tokenHash='zzdes%d' % next(_link_seq)))
    d = EventTeamLeaderModel(eventId=event.id, eventTeamId=team.id, userId=user.id, source='admin')
    db.session.add(d)
    db.session.flush()
    return d


def make_individual(db, event, team, username, parked=False):
    s = EventSessionModel(eventId=event.id, eventTeamId=team.id if team else None, otsUsername=username,
                          mode='individual', expiresAt=event.validUntil,
                          parkedAt=datetime.now() if parked else None)
    db.session.add(s)
    db.session.flush()
    return s


def test_personal_leader_gets_colour_and_lead_or_hq(data, events_enabled):
    event = make_event(data)
    red, blue = make_team(data), make_team(data, name='zz_blue', color='Blue')
    designate(data, event, red, make_user(data, 'zz_anna'))
    designate(data, event, blue, make_user(data, 'zz_bob'))
    assert etc._build_desired_state([event]) == {'zz_anna': ('Red', 'Team Lead'), 'zz_bob': ('Blue', 'Team Lead')}
    event.organizerTeamId = blue.id
    data.session.flush()
    assert etc._build_desired_state([event])['zz_bob'] == ('Blue', 'HQ')


def test_invalid_designation_gets_nothing(data, events_enabled):
    event = make_event(data)
    team = make_team(data)
    user = make_user(data, 'zz_anna')
    d = EventTeamLeaderModel(eventId=event.id, eventTeamId=team.id, userId=user.id, source='admin')
    data.session.add(d)  # no link: the team does not take part in the event
    data.session.flush()
    assert etc._build_desired_state([event]) == {}


def test_precedence_hq_over_lead_over_member_then_lowest_id(data, events_enabled):
    e1, e2 = make_event(data), make_event(data)
    red, blue, green = (make_team(data), make_team(data, name='zz_blue', color='Blue'),
                        make_team(data, name='zz_green', color='Green'))
    user = make_user(data, 'zz_anna')
    # Team Member (player in e2, Green) loses to Team Lead (designation in e1, Red)
    make_individual(data, e2, green, 'zz_anna')
    designate(data, e1, red, user)
    assert etc._build_desired_state([e1, e2])['zz_anna'] == ('Red', 'Team Lead')
    # Two Team Lead designations: the lowest id wins
    designate(data, e2, blue, user)
    assert etc._build_desired_state([e1, e2])['zz_anna'] == ('Red', 'Team Lead')
    # HQ wins over Team Lead, also from a player session in the organizer team
    e2.organizerTeamId = green.id
    data.session.flush()
    assert etc._build_desired_state([e1, e2])['zz_anna'] == ('Green', 'HQ')


def test_precedence_shared_leader_account_lead_beats_session_member(data, events_enabled):
    event = make_event(data)
    leader = make_user(data, 'zz_leader')
    red = make_team(data, leader=leader)
    blue = make_team(data, name='zz_blue', color='Blue')
    data.session.add(EventLinkModel(eventId=event.id, eventTeamId=red.id, role='leader', tokenHash='zzl1'))
    make_session(data, event, blue, 'zz_leader', mode='individual')
    assert etc._build_desired_state([event])['zz_leader'] == ('Red', 'Team Lead')


def test_sync_writes_personal_leader_colour(data, ots, events_enabled):
    event = make_event(data)
    designate(data, event, make_team(data), make_user(data, 'zz_anna'))
    ots.euds = [eud('a1', 'zz_anna')]
    etc.sync_event_team_colors()
    assert ots.profiles == {('locationTeam', 'a1'): 'Red', ('atakRoleType', 'a1'): 'Team Lead'}


def test_revoke_removes_designation_colour_value_checked(data, ots, events_enabled):
    from app.api_v1.events import _end_designation
    event = make_event(data)
    team = make_team(data)
    d = designate(data, event, team, make_user(data, 'zz_anna'))
    ots.euds = [eud('a1', 'zz_anna'), eud('a2', 'zz_anna'), eud('x1', 'zz_other')]
    ots.profiles = {('locationTeam', 'a1'): 'Red', ('atakRoleType', 'a1'): 'Team Lead',
                    ('locationTeam', 'a2'): 'Red', ('atakRoleType', 'a2'): 'Medic',
                    ('locationTeam', 'x1'): 'Red', ('atakRoleType', 'x1'): 'Team Lead'}
    _end_designation(event.id, team.id, d.userId, revoked_by=1)
    assert EventTeamLeaderModel.query.filter_by(id=d.id).count() == 0
    assert ots.profiles == {('atakRoleType', 'a2'): 'Medic',
                            ('locationTeam', 'x1'): 'Red', ('atakRoleType', 'x1'): 'Team Lead'}


def test_revoke_keeps_colour_still_desired(data, ots, events_enabled):
    from app.api_v1.events import _end_designation
    event = make_event(data)
    red, blue = make_team(data), make_team(data, name='zz_blue', color='Blue')
    user = make_user(data, 'zz_anna')
    designate(data, event, red, user)
    d = designate(data, event, blue, user)
    ots.euds = [eud('a1', 'zz_anna')]
    ots.profiles = {('locationTeam', 'a1'): 'Red', ('atakRoleType', 'a1'): 'Team Lead'}
    _end_designation(event.id, blue.id, d.userId, revoked_by=1)
    assert ots.deleted == []


def test_revoke_survives_ots_error(data, ots, events_enabled):
    from app.api_v1.events import _end_designation
    event = make_event(data)
    team = make_team(data)
    d = designate(data, event, team, make_user(data, 'zz_anna'))
    ots.euds = [eud('a1', 'zz_anna')]
    ots.profiles = {('locationTeam', 'a1'): 'Red', ('atakRoleType', 'a1'): 'Team Lead'}
    for failure in ('fail_euds', 'fail_profile_delete'):
        setattr(ots, failure, True)
        _end_designation(event.id, team.id, d.userId, revoked_by=1)
        setattr(ots, failure, False)
    assert EventTeamLeaderModel.query.filter_by(id=d.id).count() == 0


def test_ended_event_removes_designation_colour_within_24h(data, ots, events_enabled):
    event = make_event(data, start=-30, end=-2)
    designate(data, event, make_team(data), make_user(data, 'zz_anna'))
    old = make_event(data, start=-60, end=-30)
    designate(data, old, make_team(data, name='zz_blue', color='Blue'), make_user(data, 'zz_bob'))
    ots.euds = [eud('a1', 'zz_anna'), eud('a2', 'zz_anna'), eud('b1', 'zz_bob')]
    ots.profiles = {('locationTeam', 'a1'): 'Red', ('atakRoleType', 'a1'): 'Team Lead',
                    ('locationTeam', 'a2'): 'Red', ('atakRoleType', 'a2'): 'Medic',
                    ('locationTeam', 'b1'): 'Blue', ('atakRoleType', 'b1'): 'Team Lead'}
    etc.sync_event_team_colors()
    # zz_bob's event ended more than 24h ago: left alone
    assert ots.profiles == {('atakRoleType', 'a2'): 'Medic',
                            ('locationTeam', 'b1'): 'Blue', ('atakRoleType', 'b1'): 'Team Lead'}


def test_deactivated_event_designation_loses_colour(data, ots, events_enabled):
    make_session(data, make_event(data), make_team(data, name='zz_green', color='Green'), 'evt_other')
    event = make_event(data, active=False)
    designate(data, event, make_team(data), make_user(data, 'zz_anna'))
    ots.euds = [eud('a1', 'zz_anna')]
    ots.profiles = {('locationTeam', 'a1'): 'Red', ('atakRoleType', 'a1'): 'HQ'}
    etc.sync_event_team_colors()
    assert ots.profiles == {}


def test_parked_individual_loses_last_team_colour_value_checked(data, ots, events_enabled):
    event = make_event(data, mode='individual')
    team = make_team(data)
    make_individual(data, event, team, 'zz_parked', parked=True)
    ots.euds = [eud('p1', 'zz_parked'), eud('p2', 'zz_parked')]
    ots.profiles = {('locationTeam', 'p1'): 'Red', ('atakRoleType', 'p1'): 'Team Member',
                    ('locationTeam', 'p2'): 'Blue', ('atakRoleType', 'p2'): 'Medic'}
    etc.sync_event_team_colors()
    assert ots.profiles == {('locationTeam', 'p2'): 'Blue', ('atakRoleType', 'p2'): 'Medic'}


def test_teamless_individual_gets_and_loses_nothing(data, ots, events_enabled):
    event = make_event(data, mode='individual')
    make_team(data)
    make_individual(data, event, None, 'zz_new', parked=True)
    ots.euds = [eud('n1', 'zz_new')]
    ots.profiles = {('locationTeam', 'n1'): 'Red', ('atakRoleType', 'n1'): 'Team Member'}
    etc.sync_event_team_colors()
    assert ots.created == [] and ots.deleted == []


def test_close_job_parked_individual_removes_colour_keeps_account(data, ots, app, monkeypatch):
    monkeypatch.setattr(scheduler, 'app', app, raising=False)
    event = make_event(data, end=-0.5, mode='individual')
    session = make_individual(data, event, make_team(data), 'zz_player', parked=True)
    data.session.commit()
    ots.euds = [eud('p1', 'zz_player')]
    ots.profiles = {('locationTeam', 'p1'): 'Red', ('atakRoleType', 'p1'): 'Team Member'}
    jobs.close_expired_event_sessions()
    data.session.expire_all()
    assert ots.profiles == {}
    assert EventSessionModel.query.get(session.id).closedAt is not None
    assert getattr(ots, 'deactivated', []) == [] and getattr(ots, 'removed_users', []) == []


def test_user_event_colors(data):
    event = make_event(data, mode='individual')
    red, blue = make_team(data), make_team(data, name='zz_blue', color='Blue')
    user = make_user(data, 'zz_anna')
    designate(data, event, red, user)
    make_individual(data, make_event(data, mode='individual'), blue, 'zz_anna')
    make_individual(data, event, None, 'zz_anna', parked=True)  # team-less: nothing
    assert etc.user_event_colors(user) == {('Red', etc.LEADER_ROLES), ('Blue', etc.ROLE_VALUES)}


def test_revoke_of_future_event_designation_makes_no_ots_calls(data, ots, events_enabled, monkeypatch):
    from app.api_v1.events import _end_designation
    calls = []
    monkeypatch.setattr(ots, 'get_euds', lambda *a, **k: calls.append(1) or {'response': {'results': []}})
    event = make_event(data, start=24, end=30)
    team = make_team(data)
    user = make_user(data, 'zz_anna')
    d = designate(data, event, team, user)
    assert etc.user_event_colors(user) == set()
    _end_designation(event.id, team.id, d.userId, revoked_by=1)
    assert calls == [] and ots.profile_reads == 0


def test_expired_individual_player_gets_no_colour_and_loses_it(data, ots, events_enabled):
    event = make_event(data, mode='individual')
    team = make_team(data)
    user = make_user(data, 'zz_expired')
    user.expiryDate = datetime.now() - timedelta(days=1)
    make_individual(data, event, team, 'ZZ_Expired')  # session usernames may differ in case
    make_individual(data, event, team, 'zz_fine')
    assert etc._build_desired_state([event]) == {'zz_fine': ('Red', 'Team Member')}
    ots.euds = [eud('x1', 'ZZ_Expired')]
    ots.profiles = {('locationTeam', 'x1'): 'Red', ('atakRoleType', 'x1'): 'Team Member'}
    etc.sync_event_team_colors()
    assert ots.profiles == {}
