"""
Individual players get their team at the event: team-less registration with the event's
registration code, then the team's player link (logged in) or a leader/admin move.
Fake OTS, no network.
"""
import datetime

import pytest
from flask_jwt_extended import create_access_token

from app.api_v1 import events as events_mod
from app.models import (EventGroupGrantModel, EventLinkModel, EventModel, EventSessionModel, EventTeamLeaderModel,
                        EventTeamModel, GroupOnboardingCodeAssociation, GroupUserAssociation, OnboardingCodeModel,
                        OTSGroupModel, PendingRegistrationModel, UserModel)

from tests.test_event_device_accounts import TOKEN, _clean  # noqa: F401
from tests.test_event_device_moves import API, admin, ots, world  # noqa: F401
from tests.test_event_memberships import BOTH_A, PARKED, PARKED_IN, _designate, _held, _player, _reconcile, mw  # noqa: F401
from tests.test_event_links import _headers
from tests.test_event_memberships import _second_event
from tests.test_event_my_team import _leader_headers, _user


def _parked(eid):
    return {(PARKED % eid, 'OUT'), (PARKED_IN % eid, 'IN')}


@pytest.fixture
def pw(db, mw, monkeypatch):
    """mw in individual mode, plus an onboarding code (general group grp_gen and team A's group)."""
    mw['event'].playerAccessMode = 'individual'
    gen = OTSGroupModel(name='grp_gen', active=True)
    db.session.add(gen)
    code = OnboardingCodeModel(onboardingCode='EVREGCODE', name='ev reg', uses=0, autoApprove=True)
    db.session.add(code)
    db.session.flush()
    for group_id in (gen.id, mw['a'].otsGroupId):
        db.session.add(GroupOnboardingCodeAssociation(group_id=group_id, onboardingcode_id=code.id, direction='BOTH'))
    db.session.commit()
    fake = events_mod.otsClient
    monkeypatch.setattr('app.ots.otsClient', fake)
    monkeypatch.setattr('app.ots.OTSClient', lambda *a, **k: fake)
    monkeypatch.setattr('app.api_v1.auth.send_html_email', lambda *a, **k: None, raising=False)
    monkeypatch.setattr('app.email.send_html_email', lambda *a, **k: None)
    yield dict(mw, code=code, gen=gen, fake=fake)
    db.session.rollback()
    EventGroupGrantModel.query.delete()
    EventTeamLeaderModel.query.delete()
    EventModel.query.update({'registrationCodeId': None})
    EventTeamModel.query.update({'leaderUserId': None})
    EventLinkModel.query.update({'onboardingCodeId': None})
    GroupUserAssociation.query.delete()
    GroupOnboardingCodeAssociation.query.delete()
    PendingRegistrationModel.query.filter(PendingRegistrationModel.username.like('evreg%')).delete(
        synchronize_session=False)
    for ev in EventModel.query.filter_by(name='ev2').all():
        EventLinkModel.query.filter_by(eventId=ev.id).delete()
        EventSessionModel.query.filter_by(eventId=ev.id).delete()
        db.session.delete(ev)
    OnboardingCodeModel.query.filter_by(onboardingCode='EVREGCODE').delete()
    for u in UserModel.query.filter(UserModel.username.like('evreg%')).all():
        db.session.delete(u)
    db.session.commit()


def _auth(user):
    return {'Authorization': 'Bearer ' + create_access_token(identity=str(user.id))}


def _join(client, team='A', headers=None):
    return client.post('%s/join/%s%s' % (API, TOKEN, team), headers=headers or {})


def _session(username):
    events_mod.db.session.expire_all()
    return EventSessionModel.query.filter_by(otsUsername=username).one()


def _register(client, code, username='evregplayer'):
    return client.post('/api/v1/auth/register', json={
        'username': username, 'password': 'abcd!efgh', 'email': '%s@example.com' % username,
        'firstName': 'E', 'lastName': 'R', 'callsign': username, 'onboardingCode': code.onboardingCode})


# ---- A + B: registration ------------------------------------------------------------------
def test_registration_code_gives_teamless_parked_session_without_team_group(client, db, pw):
    w, fake = pw, pw['fake']
    # set behind the set-time check's back (as a later edit of the code or teams would)
    w['event'].registrationCodeId = w['code'].id
    db.session.commit()
    r = _register(client, w['code'])
    assert r.status_code in (200, 201), r.get_json()
    s = _session('evregplayer')
    assert (s.mode, s.eventTeamId, s.parkedAt is not None) == ('individual', None, True)
    # the team group is stripped, the general group stays; inside the window: the parked groups
    assert _held(fake, 'evregplayer') == {('grp_gen', 'IN'), ('grp_gen', 'OUT')} | _parked(w['eid'])
    user = UserModel.query.filter_by(username='evregplayer').one()
    assert {a.group.name for a in GroupUserAssociation.query.filter_by(user_id=user.id)} == {'grp_gen'}


def test_legacy_link_code_registration_keeps_its_team(client, db, pw):
    w, fake = pw, pw['fake']
    w['link_a'].onboardingCodeId = w['code'].id
    db.session.commit()
    r = _join(client)
    assert r.get_json()['loginRequired'] is True and r.get_json()['registerPath'] == '/register/EVREGCODE'
    assert _register(client, w['code'], 'evreglegacy').status_code in (200, 201)
    # the old flow, as before: the link's team (its code gives that team group anyway)
    s = _session('evreglegacy')
    assert s.eventTeamId == w['a'].id and s.parkedAt is None
    assert {('grp_A', 'IN'), ('grp_A', 'OUT')} <= _held(fake, 'evreglegacy')


def test_registration_code_wins_over_legacy_link_in_one_event(db, pw):
    w = pw
    w['event'].registrationCodeId = w['code'].id
    w['link_a'].onboardingCodeId = w['code'].id
    db.session.commit()
    events_mod.record_event_registration('evregboth', w['code'])
    db.session.commit()
    s = _session('evregboth')
    assert s.eventTeamId is None and s.parkedAt is not None


def test_registration_code_of_two_events_gives_two_sessions(db, pw):
    w = pw
    ev2 = _second_event(db, w)
    for ev in (w['event'], ev2):
        ev.registrationCodeId = w['code'].id
    db.session.commit()
    events_mod.record_event_registration('evregtwo', w['code'])
    db.session.commit()
    rows = EventSessionModel.query.filter_by(otsUsername='evregtwo').all()
    assert sorted(r.eventId for r in rows) == sorted([w['eid'], ev2.id])
    assert all(r.eventTeamId is None and r.parkedAt is not None for r in rows)


def test_strip_only_for_usable_events(db, pw):
    w = pw
    w['event'].registrationCodeId = w['code'].id
    db.session.commit()
    assert events_mod.registration_code_team_group_ids(w['code']) == {w['a'].otsGroupId, w['b'].otsGroupId}
    w['event'].active = False
    db.session.commit()
    assert events_mod.registration_code_team_group_ids(w['code']) == set()


def test_pending_registration_approval_applies_memberships(client, db, pw):
    w, fake = pw, pw['fake']
    w['event'].registrationCodeId = w['code'].id
    db.session.commit()
    pending = PendingRegistrationModel.create_pending_registration(
        username='evregpending', email='evregpending@example.com', password='abcd!efgh', first_name='E',
        last_name='P', callsign='evregpending', onboarding_code_id=w['code'].id, verification_token='evreg-verify',
        expires_at=datetime.datetime.now() + datetime.timedelta(hours=24))
    db.session.commit()
    r = client.post('/api/v1/pending-registrations/%d/approve' % pending.id,
                    headers=_headers(db, 'evregadmin', 'administrator'))
    assert r.status_code == 200, r.get_json()
    assert _session('evregpending').eventTeamId is None
    assert _parked(w['eid']) <= _held(fake, 'evregpending')
    assert ('grp_A', 'IN') not in _held(fake, 'evregpending')


# ---- C: the player link, logged in --------------------------------------------------------
def test_anonymous_gets_login_required(client, db, pw):
    r = _join(client)
    body = r.get_json()
    assert r.status_code == 200 and body['loginRequired'] is True and 'registerPath' not in body
    assert body['team']['name'] == 'A' and EventSessionModel.query.count() == 0


def test_scan_assigns_team_and_rescan_is_idempotent(client, db, pw):
    w, fake = pw, pw['fake']
    _player(db, w, w['user'], parked=True)
    assert _reconcile() == (1, 0) and _held(fake) == _parked(w['eid'])
    r = _join(client, headers=_auth(w['user']))
    assert r.status_code == 200 and r.get_json()['assigned'] is True
    s = _session('membermia')
    assert s.eventTeamId == w['a'].id and s.parkedAt is None
    assert _held(fake) == BOTH_A
    calls = len(fake.calls)
    r = _join(client, headers=_auth(w['user']))
    assert r.status_code == 200 and r.get_json()['assigned'] is True
    assert len(fake.calls) == calls


def test_scan_of_other_team_is_refused(client, db, pw):
    w, fake = pw, pw['fake']
    _player(db, w, w['user'], team=w['a'])
    r = _join(client, 'B', _auth(w['user']))
    assert r.status_code == 409 and r.get_json()['code'] == 'other_team'
    assert _session('membermia').eventTeamId == w['a'].id
    assert not [c for c in fake.calls if c[2] == 'grp_B']


def test_scan_by_leader_of_the_event_is_refused(client, db, pw, admin):
    w = pw
    _player(db, w, w['user'], parked=True)
    assert _designate(client, admin, w, w['b']).status_code == 201
    r = _join(client, 'A', _auth(w['user']))
    assert r.status_code == 409 and r.get_json()['code'] == 'event_leader'
    assert _session('membermia').eventTeamId is None


def test_shared_leader_kiosk_and_anchor_sessions_never_join_as_player(client, db, pw):
    """The SPA sends a shared leader session's join without its token (anonymous:
    loginRequired); with their token, leader and kiosk sessions are refused (403); a
    team's shared leader (anchor) account is treated as anonymous (loginRequired). A
    logged-in SPA shows "log out first" on loginRequired instead of the login page,
    which would send it straight back here."""
    w = pw
    anchor = _user(db, 'evregkiosk')
    assert _join(client).get_json()['loginRequired'] is True
    assert _join(client, headers=_leader_headers(anchor, w['a'], w['event'])).status_code == 403
    kiosk = {'Authorization': 'Bearer ' + create_access_token(identity=str(anchor.id),
                                                              additional_claims={'kiosk_session': 'k1'})}
    assert _join(client, headers=kiosk).status_code == 403
    w['b'].leaderUserId = anchor.id
    db.session.commit()
    r = _join(client, headers=_auth(anchor))
    assert r.status_code == 200 and r.get_json()['loginRequired'] is True
    assert EventSessionModel.query.count() == 0


def test_scan_refused_for_expired_account_and_impersonation(client, db, pw):
    w = pw
    _player(db, w, w['user'], parked=True)
    h = {'Authorization': 'Bearer ' + create_access_token(identity=str(w['uid']),
                                                          additional_claims={'impersonated_by': 1})}
    assert _join(client, headers=h).status_code == 403
    w['user'].expiryDate = datetime.datetime.now() - datetime.timedelta(days=1)
    db.session.commit()
    try:
        assert _join(client, headers=_auth(w['user'])).status_code == 403
        assert _session('membermia').eventTeamId is None
    finally:
        w['user'].expiryDate = None
        db.session.commit()


def test_scan_of_team_without_usable_group_is_refused(client, db, pw):
    w = pw
    _player(db, w, w['user'], parked=True)
    w['a'].otsGroup.ots_missing_since = datetime.datetime.now()
    db.session.commit()
    r = _join(client, headers=_auth(w['user']))
    assert r.status_code == 409 and r.get_json()['code'] == 'team_unusable' and _session('membermia').eventTeamId is None


def test_scan_by_existing_account_without_session_registers_it(client, db, pw):
    w, fake = pw, pw['fake']
    fake.fail_add_groups = {'grp_A'}
    r = _join(client, headers=_auth(w['user']))
    assert r.status_code == 502 and r.get_json()['otsMayDiffer'] is False
    assert EventSessionModel.query.count() == 0 and _held(fake) == set()
    fake.fail_add_groups = set()
    r = _join(client, headers=_auth(w['user']))
    assert r.status_code == 200 and r.get_json()['assigned'] is True
    s = _session('membermia')
    assert (s.mode, s.eventTeamId, s.parkedAt, s.expiresAt) == ('individual', w['a'].id, None, w['event'].validUntil)
    assert _held(fake) == BOTH_A


def test_scan_without_session_refused_for_expired_impersonated_and_no_ots_account(client, db, pw):
    w = pw
    h = {'Authorization': 'Bearer ' + create_access_token(identity=str(w['uid']),
                                                          additional_claims={'impersonated_by': 1})}
    r = _join(client, headers=h)
    assert r.status_code == 403 and r.get_json()['code'] == 'impersonating'
    try:
        w['user'].has_password = False
        db.session.commit()
        r = _join(client, headers=_auth(w['user']))
        assert r.status_code == 400 and r.get_json()['code'] == 'no_ots_account'
        w['user'].has_password = True
        w['user'].expiryDate = datetime.datetime.now() - datetime.timedelta(days=1)
        db.session.commit()
        r = _join(client, headers=_auth(w['user']))
        assert r.status_code == 403 and r.get_json()['code'] == 'account_expired'
    finally:
        w['user'].has_password, w['user'].expiryDate = True, None
        db.session.commit()
    assert EventSessionModel.query.count() == 0


def test_rescan_after_leader_park_is_refused(client, db, pw):
    w, fake = pw, pw['fake']
    _player(db, w, w['user'], team=w['a'], parked=True)
    _reconcile()
    for team in ('A', 'B'):
        r = _join(client, team, _auth(w['user']))
        assert r.status_code == 409 and r.get_json()['code'] == 'parked'
    s = _session('membermia')
    assert s.eventTeamId == w['a'].id and s.parkedAt is not None
    assert _held(fake) == _parked(w['eid'])


def test_ots_failure_on_assign_changes_nothing(client, db, pw):
    w, fake = pw, pw['fake']
    _player(db, w, w['user'], parked=True)
    _reconcile()
    fake.fail_add_groups = {'grp_A'}
    r = _join(client, headers=_auth(w['user']))
    assert r.status_code == 502 and r.get_json()['otsMayDiffer'] is False
    s = _session('membermia')
    assert s.eventTeamId is None and s.parkedAt is not None
    assert _held(fake) == _parked(w['eid'])


# ---- D: accounts lists ---------------------------------------------------------------------
def test_admin_moves_parks_and_cannot_close_individual_player(client, db, pw, admin):
    w, fake = pw, pw['fake']
    s = _player(db, w, w['user'], parked=True)
    _reconcile()
    rows = client.get('%s/%d/accounts' % (API, w['eid']), headers=admin).get_json()['accounts']
    row = next(r for r in rows if r['id'] == s.id)
    assert (row['mode'], row['team'], row['parked'], row['legacy']) == ('individual', None, True, False)
    url = '%s/%d/accounts/%d' % (API, w['eid'], s.id)
    r = client.post(url + '/move', headers=admin, json={'teamId': w['a'].id})
    assert r.status_code == 200 and r.get_json()['account']['team']['id'] == w['a'].id
    assert _held(fake) == BOTH_A
    r = client.post(url + '/move', headers=admin, json={'teamId': None})
    assert r.status_code == 200 and r.get_json()['account']['parked'] is True
    assert _held(fake) == _parked(w['eid'])
    assert client.post(url + '/close', headers=admin).status_code == 409
    # a team that does not take part in the event
    grp = OTSGroupModel(name='grp_X')
    db.session.add(grp)
    db.session.flush()
    outside = EventTeamModel(name='X', otsGroupId=grp.id)
    db.session.add(outside)
    db.session.commit()
    assert client.post(url + '/move', headers=admin, json={'teamId': outside.id}).status_code == 400
    # OTS down: nothing changes
    fake.fail_add_groups = {'grp_B'}
    assert client.post(url + '/move', headers=admin, json={'teamId': w['b'].id}).status_code == 502
    assert _session('membermia').parkedAt is not None and _held(fake) == _parked(w['eid'])


def test_admin_move_refused_for_event_leader_and_deleted_user(client, db, pw, admin):
    w = pw
    s = _player(db, w, w['user'], parked=True)
    url = '%s/%d/accounts/%d/move' % (API, w['eid'], s.id)
    assert _designate(client, admin, w, w['b']).status_code == 201
    r = client.post(url, headers=admin, json={'teamId': w['a'].id})
    assert r.status_code == 409 and r.get_json()['code'] == 'event_leader'
    gone = EventSessionModel(eventId=w['eid'], otsUsername='evregnobody', mode='individual',
                             expiresAt=w['event'].validUntil, parkedAt=datetime.datetime.now())
    db.session.add(gone)
    db.session.commit()
    r = client.post('%s/%d/accounts/%d/move' % (API, w['eid'], gone.id), headers=admin, json={'teamId': w['a'].id})
    assert r.status_code == 409


def test_leader_parks_and_moves_own_team_player(client, db, pw, admin):
    w, fake = pw, pw['fake']
    leader = _user(db, 'evregleader')
    assert _designate(client, admin, w, w['a'], leader).status_code == 201
    h = _auth(leader)
    s = _player(db, w, w['user'], team=w['a'])
    url = '%s/my-team/accounts/%d/move' % (API, s.id)
    r = client.post(url, headers=h, json={'teamId': None})
    assert r.status_code == 200 and r.get_json()['account']['parked'] is True
    assert _held(fake) == _parked(w['eid'])
    assert client.post(url, headers=h, json={'teamId': w['a'].id}).status_code == 200
    r = client.post(url, headers=h, json={'teamId': w['b'].id})
    assert r.status_code == 200 and r.get_json()['account']['team']['id'] == w['b'].id
    assert _held(fake) == {('grp_B', 'IN'), ('grp_B', 'OUT')}


def test_leader_adds_teamless_player_and_cannot_take_from_other_team(client, db, pw, admin):
    w, fake = pw, pw['fake']
    leader = _user(db, 'evregleader')
    assert _designate(client, admin, w, w['a'], leader).status_code == 201
    h = _auth(leader)
    teamless = _player(db, w, w['user'], parked=True)
    other = _user(db, 'evregother')
    in_b = _player(db, w, other, team=w['b'])
    rows = client.get('%s/my-team/accounts' % API, headers=h).get_json()['accounts']
    assert {r['id']: r['mode'] for r in rows} == {teamless.id: 'individual', in_b.id: 'individual'}
    r = client.post('%s/my-team/accounts/%d/move' % (API, teamless.id), headers=h, json={'teamId': w['a'].id})
    assert r.status_code == 200 and r.get_json()['account']['team']['id'] == w['a'].id
    assert _held(fake) == BOTH_A
    r = client.post('%s/my-team/accounts/%d/move' % (API, in_b.id), headers=h, json={'teamId': w['a'].id})
    assert r.status_code == 403


def test_leader_sees_only_callsigns_of_players_outside_own_team(client, db, pw, admin, monkeypatch):
    w = pw
    leader = _user(db, 'evregleader')
    assert _designate(client, admin, w, w['a'], leader).status_code == 201
    h = _auth(leader)
    teamless_user, other, mine_user = w['user'], _user(db, 'evregother'), _user(db, 'evregmine')
    teamless_user.callsign, other.callsign, mine_user.callsign = 'LONER', 'BRAVO1', 'ALPHA1'
    db.session.commit()
    teamless = _player(db, w, teamless_user, parked=True)
    in_b = _player(db, w, other, team=w['b'])
    mine = _player(db, w, mine_user, team=w['a'])
    seen = '2026-11-17T10:00:00.0000Z'
    monkeypatch.setattr(events_mod, '_read_eud_index', lambda names: {
        name: [{'callsign': 'EUD-' + name, 'uid': 'uid-' + name, 'lastSeen': seen}] for name in names})
    r = client.get('%s/my-team/accounts' % API, headers=h)
    by = {row['id']: row for row in r.get_json()['accounts']}
    assert by[mine.id]['otsUsername'] == mine_user.username and by[mine.id]['callsign'] == 'ALPHA1'
    assert by[mine.id]['euds'] == [{'callsign': 'EUD-' + mine_user.username,
                                    'uid': 'uid-' + mine_user.username, 'lastSeen': seen}]
    for s, user, callsign in ((teamless, teamless_user, 'LONER'), (in_b, other, 'BRAVO1')):
        row = by[s.id]
        assert row['callsign'] == callsign and 'otsUsername' not in row
        assert row['euds'] == [{'callsign': 'EUD-' + user.username}]
    # the account names only appear inside the own team's row
    text = r.get_data(as_text=True)
    assert teamless_user.username not in text.replace('EUD-' + teamless_user.username, '')
    assert other.username not in text.replace('EUD-' + other.username, '')
    # the portal callsign is found whatever the case of the session's account name
    in_b.otsUsername = other.username.upper()
    db.session.commit()
    rows = {row['id']: row for row in client.get('%s/my-team/accounts' % API, headers=h).get_json()['accounts']}
    assert other.username.upper() != other.username and rows[in_b.id]['callsign'] == 'BRAVO1'
    # adding the team-less player still works by session id
    r = client.post('%s/my-team/accounts/%d/move' % (API, teamless.id), headers=h, json={'teamId': w['a'].id})
    assert r.status_code == 200 and r.get_json()['account']['team']['id'] == w['a'].id


# ---- E: player links -----------------------------------------------------------------------
def test_new_individual_player_link_takes_no_code_and_legacy_is_flagged(client, db, pw, admin):
    w = pw
    group_c = OTSGroupModel(name='grp_C')
    db.session.add(group_c)
    db.session.commit()
    c = EventTeamModel(name='C', otsGroupId=group_c.id)
    db.session.add(c)
    db.session.commit()
    r = client.post('%s/%d/links' % (API, w['eid']), headers=admin,
                    json={'teamId': c.id, 'role': 'player', 'onboardingCodeId': w['code'].id})
    assert r.status_code == 400
    w['link_a'].onboardingCodeId = w['code'].id
    db.session.commit()
    links = client.get('%s/%d/links' % (API, w['eid']), headers=admin).get_json()['links']
    assert {l['eventTeamId']: l['legacyOnboardingCode'] for l in links} == {w['a'].id: True, w['b'].id: False}
