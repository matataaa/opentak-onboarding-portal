"""
Event membership fields (step 1 of event memberships): membershipLeadHours,
the event-level registration code, validUntil required for every event, and the
delete guards for event_group_grants and the registration code.
"""
import itertools
from datetime import datetime, timedelta

import pytest
from flask_jwt_extended import create_access_token

from app.models import (EventGroupGrantModel, EventLinkModel, EventModel, EventTeamLeaderModel, EventTeamModel,
                        GroupOnboardingCodeAssociation, OnboardingCodeModel, OTSGroupModel, SystemSettingsModel,
                        UserModel, UserRoleModel)

UNTIL = '2099-01-01T10:00:00'
unique = itertools.count()


def _headers(db, username, role_name):
    role = UserRoleModel.query.filter_by(name=role_name).first() or \
        UserRoleModel.create_role(name=role_name, description=role_name)
    user = UserModel.query.filter_by(username=username).first() or \
        UserModel.create_user(username=username, email=f'{username}@example.com')
    if role not in user.roles:
        user.roles.append(role)
        db.session.commit()
    token = create_access_token(identity=str(user.id), additional_claims={'roles': [role_name]})
    return {'Authorization': f'Bearer {token}'}


@pytest.fixture
def admin(db):
    return _headers(db, 'emfadmin', 'administrator')


@pytest.fixture
def events_admin(db):
    return _headers(db, 'emfevents', 'events_admin')


@pytest.fixture(autouse=True)
def _clean(db):
    old_enabled = SystemSettingsModel.get_setting('events_enabled', False)
    SystemSettingsModel.set_setting('events_enabled', True)
    yield
    db.session.rollback()
    for model in (EventGroupGrantModel, EventTeamLeaderModel, EventLinkModel, EventModel, EventTeamModel,
                  GroupOnboardingCodeAssociation):
        model.query.delete()
    for code in OnboardingCodeModel.query.filter(OnboardingCodeModel.onboardingCode.like('emf-%')).all():
        db.session.delete(code)  # also clears its role associations
    OTSGroupModel.query.filter(OTSGroupModel.name.like('emf_%')).delete(synchronize_session=False)
    db.session.commit()
    SystemSettingsModel.set_setting('events_enabled', old_enabled)


def _code(db, groups=(), roles=()):
    value = f'emf-{next(unique)}'
    code = OnboardingCodeModel(name=value, onboardingCode=value, roles=list(roles))
    db.session.add(code)
    db.session.flush()
    for group in groups:
        db.session.add(GroupOnboardingCodeAssociation(group_id=group.id, onboardingcode_id=code.id))
    db.session.commit()
    return code


def _group(db, name):
    group = OTSGroupModel(name=f'emf_{name}', active=True)
    db.session.add(group)
    db.session.commit()
    return group


def _event(db, **kwargs):
    ev = EventModel(name=f'emf event {next(unique)}', validUntil=datetime.now() + timedelta(days=1), **kwargs)
    db.session.add(ev)
    db.session.commit()
    return ev


def _team(db, group=None):
    team = EventTeamModel(name=f'emf team {next(unique)}', otsGroupId=group.id if group else None)
    db.session.add(team)
    db.session.commit()
    return team


def _create(client, headers, **body):
    return client.post('/api/v1/events', headers=headers, json={'name': 'emf', 'validUntil': UNTIL, **body})


# ---------------------------------------------------------------- membershipLeadHours

def test_lead_hours_default_and_exposed(client, admin):
    r = _create(client, admin)
    assert r.status_code == 201
    body = r.get_json()
    assert body['membershipLeadHours'] == 4
    assert body['registrationCodeId'] is None and body['registrationCode'] is None
    assert client.get(f"/api/v1/events/{body['id']}", headers=admin).get_json()['membershipLeadHours'] == 4


@pytest.mark.parametrize('value', [0, 168])
def test_lead_hours_bounds_accepted(client, admin, value):
    r = _create(client, admin, membershipLeadHours=value)
    assert r.status_code == 201 and r.get_json()['membershipLeadHours'] == value


@pytest.mark.parametrize('value', [-1, 169, '4', 4.5, True, None])
def test_lead_hours_invalid_refused(client, db, admin, value):
    assert _create(client, admin, membershipLeadHours=value).status_code == 400
    ev = _event(db)
    r = client.put(f'/api/v1/events/{ev.id}', headers=admin, json={'membershipLeadHours': value})
    assert r.status_code == 400
    db.session.refresh(ev)
    assert ev.membershipLeadHours == 4


def test_lead_hours_update(client, db, admin):
    ev = _event(db)
    r = client.put(f'/api/v1/events/{ev.id}', headers=admin, json={'membershipLeadHours': 0})
    assert r.status_code == 200 and r.get_json()['membershipLeadHours'] == 0


# ---------------------------------------------------------------- validUntil

@pytest.mark.parametrize('mode', ['individual', 'shared'])
def test_valid_until_required_on_create(client, admin, mode):
    r = client.post('/api/v1/events', headers=admin, json={'name': 'emf', 'playerAccessMode': mode})
    assert r.status_code == 400 and 'validUntil' in r.get_json()['error']
    r = client.post('/api/v1/events', headers=admin, json={'name': 'emf', 'playerAccessMode': mode, 'validUntil': ''})
    assert r.status_code == 400


def test_valid_until_cannot_be_cleared_in_individual_mode(client, db, admin):
    ev = _event(db, playerAccessMode='individual')
    r = client.put(f'/api/v1/events/{ev.id}', headers=admin, json={'validUntil': None})
    assert r.status_code == 400
    db.session.refresh(ev)
    assert ev.validUntil is not None


def test_older_event_without_valid_until_keeps_other_edits(client, db, admin):
    ev = _event(db, playerAccessMode='individual')
    ev.validUntil = None
    db.session.commit()
    assert client.put(f'/api/v1/events/{ev.id}', headers=admin, json={'name': 'renamed'}).status_code == 200
    assert client.put(f'/api/v1/events/{ev.id}', headers=admin,
                      json={'playerAccessMode': 'individual'}).status_code == 400
    assert client.put(f'/api/v1/events/{ev.id}', headers=admin, json={'validUntil': UNTIL}).status_code == 200


@pytest.mark.parametrize('field', ['validUntil', 'validFrom'])
@pytest.mark.parametrize('value', [5, True, ['2099-01-01'], {'d': 1}, 'not a date'])
def test_invalid_dates_refused_not_500(client, db, admin, field, value):
    r = _create(client, admin, **{field: value})
    assert r.status_code == 400 and r.get_json()['error'] == 'Invalid date format'
    ev = _event(db)
    until = ev.validUntil
    r = client.put(f'/api/v1/events/{ev.id}', headers=admin, json={field: value})
    assert r.status_code == 400 and r.get_json()['error'] == 'Invalid date format'
    db.session.refresh(ev)
    assert ev.validUntil == until


# ---------------------------------------------------------------- registrationCodeId

def test_registration_code_set_and_exposed(client, db, admin):
    code = _code(db)
    r = _create(client, admin, registrationCodeId=code.id)
    assert r.status_code == 201
    body = r.get_json()
    assert body['registrationCodeId'] == code.id
    assert body['registrationCode'] == {'id': code.id, 'name': code.name, 'onboardingCode': code.onboardingCode}
    r = client.put(f"/api/v1/events/{body['id']}", headers=admin, json={'registrationCodeId': None})
    assert r.status_code == 200 and r.get_json()['registrationCodeId'] is None


@pytest.mark.parametrize('value', [999999, '1', True])
def test_registration_code_invalid_refused(client, db, admin, value):
    assert _create(client, admin, registrationCodeId=value).status_code == 400
    ev = _event(db)
    assert client.put(f'/api/v1/events/{ev.id}', headers=admin, json={'registrationCodeId': value}).status_code == 400


def test_registration_code_above_the_actor_refused(client, db, events_admin):
    administrator = UserRoleModel.query.filter_by(name='administrator').first() or \
        UserRoleModel.create_role(name='administrator', description='administrator')
    code = _code(db, roles=[administrator])
    assert _create(client, events_admin, registrationCodeId=code.id).status_code == 403
    ev = _event(db)
    r = client.put(f'/api/v1/events/{ev.id}', headers=events_admin, json={'registrationCodeId': code.id})
    assert r.status_code == 403
    # Unchanged, it is not checked again: other edits keep working
    ev.registrationCodeId = code.id
    db.session.commit()
    r = client.put(f'/api/v1/events/{ev.id}', headers=events_admin,
                   json={'name': 'renamed', 'registrationCodeId': code.id})
    assert r.status_code == 200


def test_registration_code_with_a_team_group_of_the_event_refused(client, db, admin):
    red, blue, other = _group(db, 'red'), _group(db, 'blue'), _group(db, 'other')
    ev = _event(db)
    team_red, team_blue = _team(db, red), _team(db, blue)
    db.session.add(EventLinkModel(eventId=ev.id, eventTeamId=team_red.id, role='player', tokenHash='emf-h1'))
    leader = UserModel.query.filter_by(username='emfadmin').first()
    db.session.add(EventTeamLeaderModel(eventId=ev.id, eventTeamId=team_blue.id, userId=leader.id))
    db.session.commit()

    for group in (red, blue):  # team with a link, team with a personal leader designation
        r = client.put(f'/api/v1/events/{ev.id}', headers=admin,
                       json={'registrationCodeId': _code(db, groups=[other, group]).id})
        assert r.status_code == 400, group.name
        assert group.name in r.get_json()['error']
    db.session.refresh(ev)
    assert ev.registrationCodeId is None

    ok = _code(db, groups=[other])
    r = client.put(f'/api/v1/events/{ev.id}', headers=admin, json={'registrationCodeId': ok.id})
    assert r.status_code == 200 and r.get_json()['registrationCodeId'] == ok.id


def test_onboarding_code_delete_refused_while_event_uses_it(client, db, admin):
    code = _code(db)
    ev = _event(db, registrationCodeId=code.id)
    r = client.delete(f'/api/v1/onboarding-codes/{code.id}', headers=admin)
    assert r.status_code == 409 and ev.name in r.get_json()['error']
    assert OnboardingCodeModel.query.get(code.id) is not None
    ev.registrationCodeId = None
    db.session.commit()
    assert client.delete(f'/api/v1/onboarding-codes/{code.id}', headers=admin).status_code == 200


# ---------------------------------------------------------------- delete_event with grants

def test_delete_event_refused_while_grants_exist(client, db, admin):
    ev = _event(db)
    grant = EventGroupGrantModel(eventId=ev.id, userId=12345, groupName='emf_red', direction='IN', addedInOts=True)
    db.session.add(grant)
    db.session.commit()
    r = client.delete(f'/api/v1/events/{ev.id}', headers=admin)
    assert r.status_code == 409 and 'memberships' in r.get_json()['error']
    assert EventModel.query.get(ev.id) is not None
    db.session.delete(grant)
    db.session.commit()
    assert client.delete(f'/api/v1/events/{ev.id}', headers=admin).status_code == 200
    assert EventModel.query.get(ev.id) is None


def test_group_grant_unique_per_event_user_group_direction(db):
    from sqlalchemy.exc import IntegrityError
    ev = _event(db)
    db.session.add(EventGroupGrantModel(eventId=ev.id, userId=1, groupName='g', direction='IN', addedInOts=True))
    db.session.add(EventGroupGrantModel(eventId=ev.id, userId=1, groupName='g', direction='OUT', addedInOts=False))
    db.session.commit()
    db.session.add(EventGroupGrantModel(eventId=ev.id, userId=1, groupName='g', direction='IN', addedInOts=False))
    with pytest.raises(IntegrityError):
        db.session.commit()
    db.session.rollback()
