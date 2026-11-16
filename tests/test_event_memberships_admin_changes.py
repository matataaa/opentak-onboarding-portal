"""
Admin group changes (groups API add/remove, user edit) next to event grants: a side an
event grant wants stays in OTS until the event ends, only the sides the admin asked for
are stored locally, and a dropped side a grant recorded as already held goes when the
event ends. Users without grants behave as before. Fake OTS, no network.
"""
import datetime
from datetime import timedelta

import pytest

from app import ots as ots_module
from app.api_v1 import events as events_mod
from app.api_v1 import users as users_mod
from app.models import EventGroupGrantModel, GroupUserAssociation

from tests.test_event_device_accounts import _clean, _team_link  # noqa: F401
from tests.test_event_device_moves import admin, ots, world  # noqa: F401
from tests.test_event_links import _headers
from tests.test_event_memberships import BOTH_A, _designate, _grants, _held, mw  # noqa: F401
from tests.test_event_my_team import _leader_link


@pytest.fixture
def gw(db, mw, ots, monkeypatch):
    """mw plus the same fake OTS for the groups API (otsClient) and the user edit (OTSClient)."""
    monkeypatch.setattr(ots_module, 'otsClient', ots)
    monkeypatch.setattr(users_mod, 'OTSClient', lambda *a, **k: ots)
    return dict(mw, gid=mw['a'].otsGroupId, sysadmin=_headers(db, 'memgadmin', 'administrator'))


def _set(client, w, direction):
    return client.post('/api/v1/groups/%d/members' % w['gid'], headers=w['sysadmin'],
                       json={'userId': w['uid'], 'direction': direction})


def _remove(client, w, direction):
    return client.delete('/api/v1/groups/%d/members/membermia?direction=%s' % (w['gid'], direction),
                         headers=w['sysadmin'])


def _edit_groups(client, w, groups):
    return client.put('/api/v1/users/%d' % w['uid'], headers=w['sysadmin'], json={'groups': groups})


def _local(w):
    from app.models import db
    db.session.expire_all()
    return {a.group.name: a.direction for a in GroupUserAssociation.query.filter_by(user_id=w['uid'])}


def _end_event(db, w):
    w['event'].validUntil = datetime.datetime.now() - timedelta(seconds=1)
    db.session.commit()
    assert events_mod.reconcile_event_memberships() == (1, 0)


def _leader_with_direction(client, db, w, admin, direction):
    _leader_link(w['a'], w['event']).direction = direction
    db.session.commit()
    assert _designate(client, admin, w, w['a']).status_code == 201


def test_admin_sets_in_while_the_event_gives_out(client, db, gw, admin, ots):
    w = gw
    _leader_with_direction(client, db, w, admin, 'OUT')
    assert ('grp_A', 'OUT') in _held(ots)
    r = _set(client, w, 'IN')
    assert r.status_code == 200, r.get_json()
    assert r.get_json()['keptForEvent'] == ['OUT']
    assert {p for p in _held(ots) if p[0] == 'grp_A'} == BOTH_A  # the event's OUT survives
    assert _local(w) == {'grp_A': 'IN'}
    _end_event(db, w)
    assert _held(ots) == {('grp_A', 'IN')}
    assert _local(w) == {'grp_A': 'IN'}


def test_admin_sets_both_while_the_event_gives_in(client, db, gw, admin, ots):
    w = gw
    _leader_with_direction(client, db, w, admin, 'IN')
    assert _set(client, w, 'BOTH').status_code == 200
    assert _local(w) == {'grp_A': 'BOTH'}
    _end_event(db, w)
    assert _held(ots) == BOTH_A and _local(w) == {'grp_A': 'BOTH'}


def _permanent_member_and_leader(client, db, w, admin, ots):
    db.session.add(GroupUserAssociation(group_id=w['gid'], user_id=w['uid'], direction='BOTH'))
    db.session.commit()
    ots.members |= {('membermia', 'grp_A', 'IN'), ('membermia', 'grp_A', 'OUT')}
    assert _designate(client, admin, w, w['a']).status_code == 201
    assert _grants(w['uid']) == {(w['eid'], 'grp_A', d, False) for d in ('IN', 'OUT')}


def test_admin_removes_a_permanent_side_the_event_wants(client, db, gw, admin, ots):
    w = gw
    _permanent_member_and_leader(client, db, w, admin, ots)
    r = _remove(client, w, 'BOTH')
    assert r.status_code == 200, r.get_json()
    assert r.get_json()['keptForEvent'] == ['IN', 'OUT']
    assert _held(ots) == BOTH_A and _local(w) == {}  # kept in OTS while the event wants it
    assert _grants(w['uid']) == {(w['eid'], 'grp_A', d, True) for d in ('IN', 'OUT')}
    _end_event(db, w)
    assert _held(ots) == set()


def test_user_edit_unticks_a_group_the_event_wants(client, db, gw, admin, ots):
    w = gw
    _permanent_member_and_leader(client, db, w, admin, ots)
    r = _edit_groups(client, w, [])
    assert r.status_code == 200, r.get_json()
    assert r.get_json()['keptForEvent'] == {'grp_A': ['IN', 'OUT']}
    assert _held(ots) == BOTH_A and _local(w) == {}
    assert _grants(w['uid']) == {(w['eid'], 'grp_A', d, True) for d in ('IN', 'OUT')}
    _end_event(db, w)
    assert _held(ots) == set()


def test_admin_remove_of_an_event_only_side_stores_nothing(client, db, gw, admin, ots):
    w = gw
    _leader_with_direction(client, db, w, admin, 'BOTH')
    # OTS lists BOTH, all of it the event's: removing IN keeps it (the event wants it) and
    # never turns the event's OUT into a local row
    assert _remove(client, w, 'IN').status_code == 200
    assert _held(ots) == BOTH_A and _local(w) == {}


def test_users_without_grants_behave_as_before(client, db, gw, ots):
    w = gw
    ots.members |= {('membermia', 'grp_A', 'IN'), ('membermia', 'grp_A', 'OUT')}
    db.session.add(GroupUserAssociation(group_id=w['gid'], user_id=w['uid'], direction='BOTH'))
    db.session.commit()
    ots.calls.clear()
    r = _set(client, w, 'IN')
    assert r.status_code == 200 and r.get_json()['keptForEvent'] == []
    assert ots.calls == [('remove', 'membermia', 'grp_A', 'OUT')] and _local(w) == {'grp_A': 'IN'}
    ots.calls.clear()
    assert _remove(client, w, 'IN').status_code == 200
    assert ots.calls == [('remove', 'membermia', 'grp_A', 'IN')] and _local(w) == {}
    ots.calls.clear()
    assert _edit_groups(client, w, [{'id': w['gid'], 'direction': 'OUT'}]).status_code == 200
    assert ots.calls == [('add', 'membermia', 'grp_A', 'OUT')] and _local(w) == {'grp_A': 'OUT'}
    ots.calls.clear()
    r = _edit_groups(client, w, [])
    assert r.status_code == 200 and 'keptForEvent' not in r.get_json()
    assert ots.calls == [('remove', 'membermia', 'grp_A', 'OUT')] and _local(w) == {}
    assert EventGroupGrantModel.query.count() == 0


def _permanent_member_led_in(client, db, w, admin, ots):
    """Local BOTH (and BOTH in OTS); the event wants IN only: IN recorded as already held."""
    _leader_link(w['a'], w['event']).direction = 'IN'
    db.session.commit()
    db.session.add(GroupUserAssociation(group_id=w['gid'], user_id=w['uid'], direction='BOTH'))
    db.session.commit()
    ots.members |= {('membermia', 'grp_A', 'IN'), ('membermia', 'grp_A', 'OUT')}
    assert _designate(client, admin, w, w['a']).status_code == 201
    before = (_held(ots), _grants(w['uid']))
    assert (w['eid'], 'grp_A', 'IN', False) in before[1]
    return before


def test_groups_undo_with_grants_restores_ots_and_flags(client, db, gw, admin, ots, monkeypatch):
    from app.api_v1 import groups as groups_mod
    w = gw
    before = _permanent_member_led_in(client, db, w, admin, ots)

    def broken_save(group, user, dirs):
        raise RuntimeError('db down')
    monkeypatch.setattr(groups_mod, '_set_local_direction', broken_save)
    ots.calls.clear()
    # removing BOTH: OUT goes in OTS, IN is kept and handed to the event; then the save fails
    r = _remove(client, w, 'BOTH')
    assert r.status_code == 500 and r.get_json()['otsMayDiffer'] is False
    assert ('remove', 'membermia', 'grp_A', 'OUT') in ots.calls  # OTS did change, then was put back
    assert (_held(ots), _grants(w['uid'])) == before and _local(w) == {'grp_A': 'BOTH'}


def test_user_edit_undo_with_grants_restores_ots_and_flags(client, db, gw, admin, ots):
    from app.models import db as _db
    w = gw
    before = _permanent_member_led_in(client, db, w, admin, ots)
    session = _db.session
    real_commit = session.commit
    state = {'pushed': False}
    real_remove = ots.remove_user_from_group

    def remove(username, group, direction='IN'):
        state['pushed'] = True
        return real_remove(username, group, direction)

    def commit():
        if state['pushed']:
            raise RuntimeError('db down')  # the final commit, after the OTS push
        return real_commit()
    ots.remove_user_from_group = remove
    session.commit = commit
    try:
        ots.calls.clear()
        r = _edit_groups(client, w, [])
    finally:
        del session.commit
        ots.remove_user_from_group = real_remove
    session.rollback()
    assert r.status_code == 400 and 'otsMayDiffer' not in r.get_json()
    assert ('remove', 'membermia', 'grp_A', 'OUT') in ots.calls
    assert (_held(ots), _grants(w['uid'])) == before and _local(w) == {'grp_A': 'BOTH'}
