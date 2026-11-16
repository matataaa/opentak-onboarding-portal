"""
Event memberships of portal accounts: personal leaders and individual players hold their
team's OTS group only inside the event's membership window, and lose only what the event
added (event_group_grants). Fake OTS, no network. Individual sessions are made directly
in the database (the registration and assignment flows come later).
"""
import datetime
from datetime import timedelta
from unittest.mock import MagicMock

import pytest
from flask_jwt_extended import create_access_token
from sqlalchemy.exc import IntegrityError

from app import jobs
from app.api_v1 import events as events_mod
from app.api_v1 import users as users_mod
from app.extensions import scheduler
from app.models import (EventGroupGrantModel, EventLinkModel, EventModel, EventSessionModel,
                        EventTeamLeaderModel, GroupUserAssociation, OTSGroupModel, SystemSettingsModel,
                        UserModel)

from tests.test_event_device_accounts import _clean, _team_link  # noqa: F401
from tests.test_event_device_moves import API, admin, ots, world  # noqa: F401
from tests.test_event_links import _headers
from tests.test_event_my_team import _leader_link, _user
from tests.test_event_organizer import hq  # noqa: F401
from tests.test_group_sync import _login_with

PARKED = 'evt%d_parked'
PARKED_IN = 'evt%d_parked_in'
BOTH_A = {('grp_A', 'IN'), ('grp_A', 'OUT')}


@pytest.fixture
def mw(db, world, ots):
    """World (teams A, B with player links, event open) plus a portal user."""
    user = _user(db, 'membermia')
    yield dict(world, user=user, uid=user.id)
    db.session.rollback()
    EventGroupGrantModel.query.delete()
    EventTeamLeaderModel.query.delete()
    GroupUserAssociation.query.filter(GroupUserAssociation.group_id.in_(
        [g.id for g in OTSGroupModel.query.all()])).delete(synchronize_session=False)
    db.session.commit()
    events_mod._parked_cleanup_pending.clear()


def _designate(client, headers, w, team, user=None, event_id=None):
    return client.post('%s/%d/team-leaders' % (API, event_id or w['eid']), headers=headers,
                       json={'teamId': team.id, 'userId': (user or w['user']).id})


def _undesignate(client, headers, w, designation_id, event_id=None):
    return client.delete('%s/%d/team-leaders/%d' % (API, event_id or w['eid'], designation_id), headers=headers)


def _held(ots, username='membermia'):
    return {(g, d) for u, g, d in ots.members if u == username}


def _grants(uid):
    from app.models import db
    db.session.expire_all()
    return {(r.eventId, r.groupName, r.direction, r.addedInOts)
            for r in EventGroupGrantModel.query.filter_by(userId=uid).all()}


def _player(db, w, user, team=None, parked=False, event=None):
    event = event or w['event']
    s = EventSessionModel(eventId=event.id, eventTeamId=team.id if team else None, otsUsername=user.username,
                          mode='individual', expiresAt=event.validUntil,
                          parkedAt=datetime.datetime.now() if parked else None)
    db.session.add(s)
    db.session.commit()
    return s


def _reconcile():
    return events_mod.reconcile_event_memberships()


def _assert_never_anon(ots, username='membermia'):
    """Once a user held something, every later state has an IN and an OUT membership."""
    states = [groups for u, groups in ots.snapshots if u == username]
    for groups in states[1:-1] if len(states) > 2 else []:
        assert {d for _g, d in groups} == {'IN', 'OUT'}, groups


# ---- window ---------------------------------------------------------------------------
def test_window_opens_with_lead_hours_and_closes(client, db, mw, admin):
    w, ev = mw, mw['event']
    ev.validFrom = datetime.datetime.now() + timedelta(hours=2)
    ev.membershipLeadHours = 0
    db.session.commit()
    r = _designate(client, admin, w, w['a'])
    assert r.status_code == 201
    assert _held(ots_of(w)) == set() and _grants(w['uid']) == set()

    r = client.put('%s/%d' % (API, w['eid']), headers=admin, json={'membershipLeadHours': 4})
    assert r.status_code == 200 and (r.get_json()['membershipsUpdated'], r.get_json()['membershipsFailed']) == (1, 0)
    assert _held(ots_of(w)) == BOTH_A
    assert _grants(w['uid']) == {(w['eid'], 'grp_A', 'IN', True), (w['eid'], 'grp_A', 'OUT', True)}

    # validUntil moved earlier than now: the window closes and the event's additions go
    past = (datetime.datetime.now() - timedelta(minutes=1)).isoformat()
    r = client.put('%s/%d' % (API, w['eid']), headers=admin, json={'validUntil': past})
    assert r.status_code == 200 and r.get_json()['membershipsUpdated'] == 1
    assert _held(ots_of(w)) == set() and _grants(w['uid']) == set()


def test_deactivate_and_job_after_valid_until(client, db, mw, admin):
    w = mw
    assert _designate(client, admin, w, w['a']).status_code == 201
    assert _held(ots_of(w)) == BOTH_A
    r = client.put('%s/%d' % (API, w['eid']), headers=admin, json={'active': False})
    assert r.get_json()['membershipsUpdated'] == 1 and _held(ots_of(w)) == set()
    r = client.put('%s/%d' % (API, w['eid']), headers=admin, json={'active': True})
    assert r.get_json()['membershipsUpdated'] == 1 and _held(ots_of(w)) == BOTH_A
    # the event ends on its own: the job removes the memberships
    w['event'].validUntil = datetime.datetime.now() - timedelta(seconds=1)
    db.session.commit()
    assert _reconcile() == (1, 0)
    assert _held(ots_of(w)) == set() and _grants(w['uid']) == set()


def test_quiet_system_makes_no_ots_calls(client, db, mw, admin, monkeypatch):
    w, fake = mw, ots_of(mw)
    assert _designate(client, admin, w, w['a']).status_code == 201
    calls = []
    for name in ('get_group_members', 'add_user_to_group', 'remove_user_from_group', 'create_group',
                 'delete_group', 'get_groups'):
        original = getattr(fake, name)
        monkeypatch.setattr(fake, name, lambda *a, _n=name, _o=original, **k: calls.append(_n) or _o(*a, **k))
    assert _reconcile() == (0, 0)
    assert calls == []


# ---- what the event added, and only that, goes -----------------------------------------
def test_already_had_side_is_kept(client, db, mw, admin):
    w, fake = mw, ots_of(mw)
    fake.members.add(('membermia', 'grp_A', 'IN'))
    r = _designate(client, admin, w, w['a'])
    assert r.status_code == 201
    assert [c for c in fake.calls if c[1] == 'membermia'] == [('add', 'membermia', 'grp_A', 'OUT')]
    assert _grants(w['uid']) == {(w['eid'], 'grp_A', 'IN', False), (w['eid'], 'grp_A', 'OUT', True)}
    r = _undesignate(client, admin, w, r.get_json()['id'])
    assert r.get_json()['groupsPending'] is False
    assert _held(fake) == {('grp_A', 'IN')} and _grants(w['uid']) == set()


def _second_event(db, w):
    now = datetime.datetime.now()
    ev2 = EventModel(name='ev2', playerAccessMode='individual', validFrom=now - timedelta(hours=1),
                     validUntil=now + timedelta(hours=5))
    db.session.add(ev2)
    db.session.commit()
    db.session.add(EventLinkModel(eventId=ev2.id, eventTeamId=w['a'].id, role='player',
                                  tokenHash=events_mod._hash_token('ev2-a'), tokenVersion=1, tokenNonce='n2'))
    db.session.commit()
    return ev2


def test_overlapping_events_on_one_group(client, db, mw, admin):
    w, fake = mw, ots_of(mw)
    ev2 = _second_event(db, w)
    try:
        d1 = _designate(client, admin, w, w['a']).get_json()
        reads = []
        orig = fake.get_group_members
        fake.get_group_members = lambda name: reads.append(name) or orig(name)
        d2 = _designate(client, admin, w, w['a'], event_id=ev2.id).get_json()
        assert reads == []  # copied from the other event's rows
        assert _grants(w['uid']) == {(e, 'grp_A', d, True) for e in (w['eid'], ev2.id) for d in ('IN', 'OUT')}
        _undesignate(client, admin, w, d1['id'])
        assert _held(fake) == BOTH_A  # the other event still wants it
        _undesignate(client, admin, w, d2['id'], event_id=ev2.id)
        assert _held(fake) == set() and _grants(w['uid']) == set()
    finally:
        db.session.rollback()
        EventGroupGrantModel.query.filter_by(eventId=ev2.id).delete()
        EventTeamLeaderModel.query.filter_by(eventId=ev2.id).delete()
        db.session.commit()


def test_admin_permanent_membership_survives_the_event(client, db, mw, admin):
    w, fake = mw, ots_of(mw)
    d = _designate(client, admin, w, w['a']).get_json()
    # an admin makes it permanent during the event (what the groups API stores)
    db.session.add(GroupUserAssociation(group_id=w['a'].otsGroupId, user_id=w['uid'], direction='BOTH'))
    db.session.commit()
    _undesignate(client, admin, w, d['id'])
    assert _held(fake) == BOTH_A and _grants(w['uid']) == set()
    assert not [c for c in fake.calls if c[0] == 'remove' and c[1] == 'membermia']


# ---- directions, organizer, parked -------------------------------------------------------
def test_leader_link_direction_and_parked_sides(client, db, mw, admin):
    w, fake = mw, ots_of(mw)
    link = _leader_link(w['a'], w['event'])
    link.direction = 'IN'
    db.session.commit()
    assert _designate(client, admin, w, w['a']).status_code == 201
    eid = w['eid']
    assert _held(fake) == {('grp_A', 'IN'), (PARKED % eid, 'OUT')}
    assert {PARKED % eid, PARKED_IN % eid} <= fake.groups
    r = client.put('%s/links/%d' % (API, link.id), headers=admin, json={'direction': 'OUT'})
    assert r.get_json()['membershipsUpdated'] == 1
    assert _held(fake) == {('grp_A', 'OUT'), (PARKED_IN % eid, 'IN')}
    r = client.put('%s/links/%d' % (API, link.id), headers=admin, json={'direction': 'BOTH'})
    assert r.get_json()['membershipsUpdated'] == 1 and _held(fake) == BOTH_A
    # no grant holds the parked groups any more: they are deleted
    assert {PARKED % eid, PARKED_IN % eid} <= set(fake.deleted_groups)
    _assert_never_anon(fake)


def test_hq_leader_gets_organizer_pairs(client, db, hq, ots, admin):
    w = hq
    user = _user(db, 'membermia')
    try:
        assert _designate(client, admin, w, w['h'], user).status_code == 201
        assert _held(ots) == {('grp_H', 'IN'), ('grp_H', 'OUT'), ('grp_A', 'OUT'), ('grp_B', 'OUT')}
        r = client.put('%s/%d' % (API, w['eid']), headers=admin, json={'organizerDirection': 'BOTH'})
        assert r.get_json()['membershipsUpdated'] == 1
        assert _held(ots) == {(g, d) for g in ('grp_H', 'grp_A', 'grp_B') for d in ('IN', 'OUT')}
    finally:
        db.session.rollback()
        EventGroupGrantModel.query.delete()
        EventTeamLeaderModel.query.delete()
        db.session.commit()


def test_players_always_hold_both_sides(client, db, mw):
    w, fake, eid = mw, ots_of(mw), mw['eid']
    w['link_a'].direction = 'IN'
    w['link_b'].direction = 'OUT'
    db.session.commit()
    cases = [('plnoteam', None, False, {(PARKED % eid, 'OUT'), (PARKED_IN % eid, 'IN')}),
             ('plparked', w['a'], True, {(PARKED % eid, 'OUT'), (PARKED_IN % eid, 'IN')}),
             ('plinonly', w['a'], False, {('grp_A', 'IN'), (PARKED % eid, 'OUT')}),
             ('ploutonly', w['b'], False, {('grp_B', 'OUT'), (PARKED_IN % eid, 'IN')})]
    users = []
    for name, team, parked, _expected in cases:
        users.append(_user(db, name))
        _player(db, w, users[-1], team, parked)
    try:
        assert _reconcile() == (4, 0)
        for (name, _t, _p, expected) in cases:
            assert _held(fake, name) == expected, name
        # a leader of the event gets the leader's memberships only
        r = _designate(client, _headers(db, 'mvadmin', 'events_admin'), w, w['b'], users[0])
        assert r.status_code == 201
        assert _held(fake, 'plnoteam') == {('grp_B', 'IN'), ('grp_B', 'OUT')}
    finally:
        db.session.rollback()
        EventGroupGrantModel.query.delete()
        EventTeamLeaderModel.query.delete()
        db.session.commit()


def test_leader_qr_bind_and_link_regenerate(client, db, mw, admin):
    w, fake = mw, ots_of(mw)
    link = _leader_link(w['a'], w['event'])
    h = {'Authorization': 'Bearer ' + create_access_token(identity=str(w['uid']))}
    url = '%s/join/leader-tok-%d' % (API, w['a'].id)
    fake.fail_add_groups = {'grp_A'}
    r = client.post(url, headers=h)
    assert r.status_code == 502 and r.get_json() == {'error': events_mod.MEMBERSHIP_OTS_ERROR, 'otsMayDiffer': False}
    assert EventTeamLeaderModel.query.count() == 0 and _held(fake) == set()
    fake.fail_add_groups = set()
    r = client.post(url, headers=h)
    assert r.status_code == 200 and r.get_json()['mode'] == 'leader-account'
    assert _held(fake) == BOTH_A
    # regenerating the link ends the binding, and the membership with it
    r = client.post('%s/links/%d/revoke' % (API, link.id), headers=admin)
    assert r.status_code == 200 and r.get_json()['groupsPending'] is False
    assert _held(fake) == set() and _grants(w['uid']) == set()


# ---- failures -----------------------------------------------------------------------------
def test_ots_failure_on_designation_create_changes_nothing(client, db, mw, admin):
    w, fake = mw, ots_of(mw)
    fake.fail_add_groups = {'grp_A'}
    r = _designate(client, admin, w, w['a'])
    assert r.status_code == 502 and r.get_json() == {'error': events_mod.MEMBERSHIP_OTS_ERROR, 'otsMayDiffer': False}
    assert EventTeamLeaderModel.query.count() == 0 and _grants(w['uid']) == set() and _held(fake) == set()
    from app.models import EventLeaderSessionModel
    assert EventLeaderSessionModel.query.filter_by(userId=w['uid']).count() == 0
    # an unreadable group is a failure too
    fake.fail_add_groups = set()
    fake.get_group_members = MagicMock(side_effect=RuntimeError('ots down'))
    assert _designate(client, admin, w, w['a']).status_code == 502
    assert EventTeamLeaderModel.query.count() == 0


def test_commit_failure_reverts_ots(client, db, mw, admin, monkeypatch):
    w, fake = mw, ots_of(mw)
    real_commit = events_mod.db.session.commit
    state = {'failed': False}

    def failing_commit():
        if not state['failed']:
            state['failed'] = True
            raise RuntimeError('db down')
        return real_commit()

    monkeypatch.setattr(events_mod, '_commit_with_memberships', _wrap_commit(failing_commit))
    r = _designate(client, admin, w, w['a'])
    assert r.status_code == 500 and r.get_json()['otsMayDiffer'] is False
    assert _held(fake) == set() and EventTeamLeaderModel.query.count() == 0
    assert ('add', 'membermia', 'grp_A', 'IN') in fake.calls  # it was added, then put back


def _wrap_commit(commit):
    """_commit_with_memberships with db.session.commit replaced while it runs."""
    original = events_mod._commit_with_memberships

    def run(user_id, stage):
        session = events_mod.db.session
        saved = session.commit
        session.commit = commit
        try:
            return original(user_id, stage)
        finally:
            session.commit = saved
    return run


def test_revocation_with_ots_down_ends_access_and_job_heals(client, db, mw, admin):
    w, fake = mw, ots_of(mw)
    d = _designate(client, admin, w, w['a']).get_json()
    fake.fail_remove_groups = {'grp_A'}
    r = _undesignate(client, admin, w, d['id'])
    assert r.status_code == 200 and r.get_json()['groupsPending'] is True
    assert EventTeamLeaderModel.query.count() == 0
    assert _held(fake) == BOTH_A and len(_grants(w['uid'])) == 2  # kept for the retry
    assert _reconcile() == (0, 1)
    fake.fail_remove_groups = set()
    assert _reconcile() == (1, 0)
    assert _held(fake) == set() and _grants(w['uid']) == set()


@pytest.mark.parametrize('concurrent_flag', [None, False])
def test_unique_clash_with_a_concurrent_reconcile_does_not_revert(db, mw, concurrent_flag):
    """concurrent_flag False: the other reconcile read OTS after this one's add and
    recorded the side as already held; it is still the event's and must go later."""
    w, fake = mw, ots_of(mw)
    _player(db, w, w['user'], w['a'])
    session = events_mod.db.session
    real_commit = session.commit
    state = {'clashed': False}

    def clashing_commit():
        if state['clashed']:
            return real_commit()
        state['clashed'] = True
        # Another reconcile of the same user commits the same rows first
        rows = [(r.eventId, r.userId, r.groupName, r.direction, r.addedInOts)
                for r in session.new if isinstance(r, EventGroupGrantModel)]
        session.rollback()
        for e, u, g, d, a in rows:
            session.add(EventGroupGrantModel(eventId=e, userId=u, groupName=g, direction=d,
                                             addedInOts=a if concurrent_flag is None else concurrent_flag))
        real_commit()
        raise IntegrityError('INSERT', {}, Exception('unique'))

    session.commit = clashing_commit
    try:
        assert events_mod.reconcile_user_event_memberships(w['uid']) == 'changed'
    finally:
        del session.commit
    assert state['clashed']
    assert _held(fake) == BOTH_A
    assert not [c for c in fake.calls if c[0] == 'remove' and c[1] == 'membermia']
    assert _grants(w['uid']) == {(w['eid'], 'grp_A', 'IN', True), (w['eid'], 'grp_A', 'OUT', True)}
    # and they go when the event ends
    w['event'].validUntil = datetime.datetime.now() - timedelta(seconds=1)
    db.session.commit()
    assert _reconcile() == (1, 0)
    assert _held(fake) == set() and _grants(w['uid']) == set()


def test_side_already_gone_in_ots_is_not_removed_again(client, db, mw, admin):
    w, fake = mw, ots_of(mw)
    d = _designate(client, admin, w, w['a']).get_json()
    # an admin removed the membership in OTS directly; a remove would now be refused
    fake.members -= {('membermia', 'grp_A', 'IN'), ('membermia', 'grp_A', 'OUT')}
    fake.fail_remove_groups = {'grp_A'}
    r = _undesignate(client, admin, w, d['id'])
    assert r.get_json()['groupsPending'] is False
    assert _grants(w['uid']) == set()
    assert not [c for c in fake.calls if c[0] == 'remove' and c[1] == 'membermia']


def test_one_failing_user_does_not_stop_the_others(db, mw):
    w, fake = mw, ots_of(mw)
    other = _user(db, 'memberbob')
    _player(db, w, w['user'], w['a'])
    _player(db, w, other, w['b'])
    orig = fake.get_group_members

    def members(name):
        if name == 'grp_A':
            raise RuntimeError('ots down')
        return orig(name)
    fake.get_group_members = members
    assert _reconcile() == (1, 1)
    assert _held(fake) == set() and _held(fake, 'memberbob') == {('grp_B', 'IN'), ('grp_B', 'OUT')}


def test_failed_revert_reports_ots_may_differ(client, db, mw, admin):
    w, fake, eid = mw, ots_of(mw), mw['eid']
    _leader_link(w['a'], w['event']).direction = 'IN'
    db.session.commit()
    # the parked OUT is added first, grp_A fails, and taking the parked OUT back fails too
    fake.fail_add_groups = {'grp_A'}
    fake.fail_remove_groups = {PARKED % eid}
    r = _designate(client, admin, w, w['a'])
    assert r.status_code == 502
    assert r.get_json() == {'error': events_mod.MEMBERSHIP_OTS_DIFFER_ERROR, 'otsMayDiffer': True}
    assert EventTeamLeaderModel.query.count() == 0 and _grants(w['uid']) == set()


def test_expired_player_gets_nothing(db, mw):
    w, fake = mw, ots_of(mw)
    _player(db, w, w['user'], w['a'])
    assert _reconcile() == (1, 0) and _held(fake) == BOTH_A
    w['user'].expiryDate = datetime.datetime.now() - timedelta(minutes=1)
    db.session.commit()
    try:
        assert _reconcile() == (1, 0)
        assert _held(fake) == set() and _grants(w['uid']) == set()
    finally:
        w['user'].expiryDate = None
        db.session.commit()


def test_user_without_ots_account_cannot_be_a_leader(client, db, mw, admin):
    w, fake = mw, ots_of(mw)
    w['user'].has_password = False  # an OIDC user that has not set a password
    db.session.commit()
    try:
        r = _designate(client, admin, w, w['a'])
        assert r.status_code == 400 and r.get_json()['code'] == 'no_ots_account'
        _leader_link(w['a'], w['event'])
        h = {'Authorization': 'Bearer ' + create_access_token(identity=str(w['uid']))}
        r = client.post('%s/join/leader-tok-%d' % (API, w['a'].id), headers=h)
        assert r.status_code == 400 and r.get_json()['code'] == 'no_ots_account'
        assert EventTeamLeaderModel.query.count() == 0 and fake.calls == []
    finally:
        w['user'].has_password = None
        db.session.commit()


# ---- login mirror -------------------------------------------------------------------------
def test_login_mirror_ignores_event_only_sides(client, db, mw, monkeypatch):
    w = mw
    _player(db, w, w['user'], w['a'])
    assert _reconcile() == (1, 0)
    # a permanent OUT on B, and the event adds nothing there
    db.session.add(GroupUserAssociation(group_id=w['b'].otsGroupId, user_id=w['uid'], direction='OUT'))
    db.session.commit()
    _login_with(client, monkeypatch, 'membermia', ['grp_A', 'grp_B'],
                [('grp_A', 'IN'), ('grp_A', 'OUT'), ('grp_B', 'OUT')])
    db.session.expire_all()
    rows = {a.group.name: a.direction for a in GroupUserAssociation.query.filter_by(user_id=w['uid'])}
    assert rows == {'grp_B': 'OUT'}
    # after the event OTS no longer lists A: still no row
    w['event'].validUntil = datetime.datetime.now() - timedelta(seconds=1)
    db.session.commit()
    _reconcile()
    _login_with(client, monkeypatch, 'membermia', ['grp_B'], [('grp_B', 'OUT')])
    db.session.expire_all()
    rows = {a.group.name: a.direction for a in GroupUserAssociation.query.filter_by(user_id=w['uid'])}
    assert rows == {'grp_B': 'OUT'}


def test_login_mirror_keeps_a_permanent_side_next_to_an_event_side(client, db, mw, monkeypatch):
    w = mw
    db.session.add(GroupUserAssociation(group_id=w['a'].otsGroupId, user_id=w['uid'], direction='OUT'))
    db.session.add(EventGroupGrantModel(eventId=w['eid'], userId=w['uid'], groupName='grp_A', direction='IN',
                                        addedInOts=True))
    db.session.commit()
    _login_with(client, monkeypatch, 'membermia', ['grp_A'], [('grp_A', 'IN'), ('grp_A', 'OUT')])
    db.session.expire_all()
    (row,) = GroupUserAssociation.query.filter_by(user_id=w['uid']).all()
    assert row.direction == 'OUT'
    # OTS lists A only through the event's IN: the permanent OUT is gone in OTS, so is the row
    _login_with(client, monkeypatch, 'membermia', ['grp_A'], [('grp_A', 'IN')])
    db.session.expire_all()
    assert GroupUserAssociation.query.filter_by(user_id=w['uid']).count() == 0


# ---- user delete, parked groups -------------------------------------------------------------
def test_user_deleted_mid_event_admin_path(client, db, mw, monkeypatch):
    w, fake, eid = mw, ots_of(mw), mw['eid']
    victim = _user(db, 'membervic')
    s = _player(db, w, victim)  # team-less: holds the parked groups
    assert _reconcile() == (1, 0)
    assert {PARKED % eid, PARKED_IN % eid} <= fake.groups
    monkeypatch.setattr(users_mod, 'OTSClient', lambda *a, **k: MagicMock())
    r = client.delete('/api/v1/users/%d' % victim.id, headers=_headers(db, 'memuseradmin', 'user_admin'))
    assert r.status_code == 200, r.get_json()
    db.session.expire_all()
    s = EventSessionModel.query.get(s.id)
    assert s.closedAt is not None and s.closeReason == 'user deleted'
    assert EventGroupGrantModel.query.count() == 0
    # the next job run deletes the parked groups nobody holds any more
    _reconcile()
    assert {PARKED % eid, PARKED_IN % eid} <= set(fake.deleted_groups)


def test_user_deleted_mid_event_expiry_job(app, db, mw, monkeypatch):
    w, fake = mw, ots_of(mw)
    victim = _user(db, 'memberexp')
    s = _player(db, w, victim, w['a'])
    assert _reconcile() == (1, 0)
    victim.expiryDate = datetime.datetime.now() - timedelta(days=1)
    db.session.commit()
    fake.users.append((victim.username, ['user']))
    SystemSettingsModel.set_setting('remove_expired_accounts_enabled', True)
    monkeypatch.setattr(scheduler, 'app', app, raising=False)
    try:
        jobs.remove_expired_accounts()
    finally:
        SystemSettingsModel.set_setting('remove_expired_accounts_enabled', False)
    db.session.expire_all()
    assert UserModel.query.filter_by(username='memberexp').first() is None
    assert EventSessionModel.query.get(s.id).closeReason == 'user deleted'
    assert EventGroupGrantModel.query.count() == 0


def test_grants_of_a_vanished_user_are_dropped(db, mw):
    db.session.add(EventGroupGrantModel(eventId=mw['eid'], userId=987654, groupName='grp_A', direction='IN',
                                        addedInOts=True))
    db.session.commit()
    assert _reconcile() == (1, 0)
    assert EventGroupGrantModel.query.count() == 0


def test_parked_groups_kept_while_grants_hold_them(db, mw, monkeypatch):
    w, fake, eid = mw, ots_of(mw), mw['eid']
    s = _player(db, w, w['user'])
    assert _reconcile() == (1, 0)
    assert events_mod.cleanup_parked_group(eid) is False
    assert {PARKED % eid, PARKED_IN % eid} <= fake.groups
    # the player gets a team; deleting the now unused parked groups fails once
    s.eventTeamId = w['a'].id
    db.session.commit()
    real_delete = fake.delete_group
    monkeypatch.setattr(fake, 'delete_group', MagicMock(side_effect=RuntimeError('ots down')))
    assert _reconcile() == (1, 0)
    assert _held(fake) == BOTH_A and eid in events_mod._parked_cleanup_pending
    monkeypatch.setattr(fake, 'delete_group', real_delete)
    assert _reconcile() == (0, 0)  # the retry
    assert {PARKED % eid, PARKED_IN % eid} <= set(fake.deleted_groups)
    assert eid not in events_mod._parked_cleanup_pending


def test_close_job_runs_the_membership_reconcile(app, db, mw, monkeypatch):
    w, fake = mw, ots_of(mw)
    _player(db, w, w['user'], w['a'])
    monkeypatch.setattr(scheduler, 'app', app, raising=False)
    jobs.close_expired_event_sessions()
    assert _held(fake) == BOTH_A


def ots_of(w):
    """The fake OTS of the test (the `ots` fixture patched it into the events module)."""
    return events_mod.otsClient
