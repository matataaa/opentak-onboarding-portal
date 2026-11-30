"""
Event Team Colour Sync Service

Applies an event team's colour to the ATAK devices (EUDs) of the people
playing in that team, using OTS device profiles (/api/profiles).

Profiles written per EUD (eud_uid is always set; a profile without one would
apply to every device):
- locationTeam = team colour
- atakRoleType = HQ for the event's organizer (HQ) team, Team Lead for leaders
  (a leader's own devices, the team's shared leader account and personal
  leaders designated for the event), else Team Member

Who gets a colour is derived only from portal-owned data (event sessions, valid
personal leader designations and the team's leader account), never from the
team's OTS group members, because that group also contains self-service users.

One colour per account: when an account has several roles in the open events
(player session, personal leader designation, shared leader account), the
highest role wins (HQ > Team Lead > Team Member); on a tie a designation goes
before a player session before a shared leader account, then the lowest row id.

Colours are only removed value-checked (_delete_profiles), so values set by
hand survive, and never while the account is still given a colour.
"""

from datetime import datetime, timedelta
from flask import current_app
from sqlalchemy.orm import joinedload
from app.models import (
    db, EventModel, EventLinkModel, EventSessionModel, EventTeamLeaderModel, EventTeamModel, SystemSettingsModel,
    UserModel,
)
from app.ots import otsClient

COLOR_KEY = 'locationTeam'
ROLE_KEY = 'atakRoleType'
ROLE_VALUE = 'Team Member'
ROLE_LEAD = 'Team Lead'
ROLE_HQ = 'HQ'
# Every role this service writes: only these are removed again, so a role an
# admin set by hand (e.g. Medic) survives moves, parking and the event's end.
ROLE_VALUES = (ROLE_VALUE, ROLE_LEAD, ROLE_HQ)
# Roles a personal leader designation writes
LEADER_ROLES = (ROLE_LEAD, ROLE_HQ)
# Precedence when an account has several roles: lowest rank wins
ROLE_RANK = {ROLE_HQ: 0, ROLE_LEAD: 1, ROLE_VALUE: 2}
# Tie-break between sources of the same role
SOURCE_DESIGNATION, SOURCE_SESSION, SOURCE_LEADER_LINK = 0, 1, 2
VALUE_CLASS = 'class java.lang.String'


def _event_open(event, now):
    """Active and its window contains now (a missing bound is open)."""
    return bool(event.active and (not event.validFrom or event.validFrom <= now)
                and (not event.validUntil or now < event.validUntil))


def _open_events(now):
    """Active events whose window contains now (a missing bound is open)."""
    return [e for e in EventModel.query.filter_by(active=True).all() if _event_open(e, now)]


def _expired_usernames(usernames, now):
    """Lower-cased usernames of portal accounts that have expired (as _user_expired)."""
    names = list({u.lower() for u in usernames if u})
    if not names:
        return set()
    return {row[0].lower() for row in db.session.query(UserModel.username).filter(
        db.func.lower(UserModel.username).in_(names),
        UserModel.expiryDate.isnot(None), UserModel.expiryDate < now).all()}


def _role_for(event, team_id, leader):
    """ATAK role: the organizer (HQ) team wins over leader, then Team Member."""
    if event and event.organizerTeamId is not None and event.organizerTeamId == team_id:
        return ROLE_HQ
    return ROLE_LEAD if leader else ROLE_VALUE


def _build_desired_state(events):
    """Return {username: (colour, role)} for the given open events (precedence: module docstring)."""
    from app.api_v1.events import TAK_TEAM_COLORS, _designation_valid  # lazy: avoids a circular import
    event_ids = [e.id for e in events]
    by_id = {e.id: e for e in events}
    best = {}
    now = datetime.now()

    def offer(username, color, role, source, row_id):
        if not username or color not in TAK_TEAM_COLORS:
            return
        key = (ROLE_RANK[role], source, row_id)
        if username not in best or key < best[username][0]:
            best[username] = (key, (color, role))

    sessions = EventSessionModel.query.filter(
        EventSessionModel.eventId.in_(event_ids),
        EventSessionModel.mode.in_(['shared', 'device', 'individual']),
        EventSessionModel.closedAt.is_(None),
        EventSessionModel.parkedAt.is_(None),
    ).all()
    # An expired portal account keeps its individual session but gets no colour
    expired = _expired_usernames([s.otsUsername for s in sessions if s.mode == 'individual'], now)
    for session in sessions:
        if session.mode == 'individual' and (session.otsUsername or '').lower() in expired:
            continue
        if session.team:
            offer(session.otsUsername, session.team.color,
                  _role_for(by_id.get(session.eventId), session.eventTeamId, session.role == 'leader'),
                  SOURCE_SESSION, session.id)

    designations = EventTeamLeaderModel.query.filter(EventTeamLeaderModel.eventId.in_(event_ids)).all()
    for d in designations:
        event = by_id[d.eventId]
        if d.team and d.user and _designation_valid(d, event, window_open=lambda e: e.id in by_id):
            offer(d.user.username, d.team.color, _role_for(event, d.eventTeamId, True),
                  SOURCE_DESIGNATION, d.id)

    leader_links = EventLinkModel.query.filter(
        EventLinkModel.eventId.in_(event_ids), EventLinkModel.role == 'leader'
    ).all()
    for link in leader_links:
        team = link.team
        if team and team.leaderUser:
            offer(team.leaderUser.username, team.color, _role_for(by_id.get(link.eventId), team.id, True),
                  SOURCE_LEADER_LINK, link.id)
    return {username: value for username, (_key, value) in best.items()}


def _designation_ended(event, now):
    """True for an event whose designations may still hold a colour although the event
    is not open: it ended within the last 24h, or it was deactivated after it started
    and has not ended yet."""
    if event.validUntil and now - timedelta(hours=24) <= event.validUntil < now:
        return True
    started = not event.validFrom or event.validFrom <= now
    return not event.active and started and (not event.validUntil or event.validUntil >= now)


def _colour_event_ids(now):
    """Ids of the events whose designations can have given a colour: open, or _designation_ended."""
    return {e.id for e in EventModel.query.all() if _event_open(e, now) or _designation_ended(e, now)}


def designation_colors(designations, now=None):
    """{username: {(colour, LEADER_ROLES)}} for the designations whose event is open or
    _designation_ended (a future event's designation never gave a colour)."""
    now = now or datetime.now()
    result = {}
    for d in designations:
        if d.user and d.team and d.event and (_event_open(d.event, now) or _designation_ended(d.event, now)):
            result.setdefault(d.user.username, set()).add((d.team.color, LEADER_ROLES))
    return result


def _ended_colors(events, now, desired):
    """{username: {(colour, roles)}} of colours to remove value-checked from accounts
    that are not in desired: personal leader designations of the open events that are
    no longer valid or of events that ended within 24h or were deactivated, and
    individual players of the open events parked by their leader (their last team) or
    whose portal account expired."""
    from app.api_v1.events import TAK_TEAM_COLORS  # lazy: avoids a circular import
    open_ids = {e.id for e in events}
    ended = {}

    def add(username, color, roles):
        if username and username not in desired and color in TAK_TEAM_COLORS:
            ended.setdefault(username, set()).add((color, roles))

    designations = EventTeamLeaderModel.query.options(
        joinedload(EventTeamLeaderModel.user), joinedload(EventTeamLeaderModel.team)).filter(
        EventTeamLeaderModel.eventId.in_(open_ids | _colour_event_ids(now))).all()
    # A valid designation of an open event made its user desired, so add() skips it
    for d in designations:
        if d.user and d.team:
            add(d.user.username, d.team.color, LEADER_ROLES)

    if open_ids:
        sessions = EventSessionModel.query.options(joinedload(EventSessionModel.team)).filter(
            EventSessionModel.eventId.in_(open_ids),
            EventSessionModel.mode == 'individual',
            EventSessionModel.closedAt.is_(None),
            EventSessionModel.eventTeamId.isnot(None),
        ).all()
        expired = _expired_usernames([s.otsUsername for s in sessions if s.parkedAt is None], now)
        for session in sessions:
            if session.team and (session.parkedAt is not None or (session.otsUsername or '').lower() in expired):
                add(session.otsUsername, session.team.color, ROLE_VALUES)
    return ended


def _unwanted_device_usernames(events, desired):
    """Usernames of open device sessions that must not carry a team colour
    (parked, or their team has no valid colour)."""
    sessions = EventSessionModel.query.filter(
        EventSessionModel.eventId.in_([e.id for e in events]),
        EventSessionModel.mode == 'device',
        EventSessionModel.closedAt.is_(None),
    ).all()
    return {s.otsUsername for s in sessions if s.otsUsername and s.otsUsername not in desired}


def _delete_unwanted_device_profiles(uid, existing):
    """Remove colour/role profiles of a device EUD that no longer gets a colour.

    The old team colour is not known (the team may have lost its colour), so only
    values this service can have written are deleted: a TAK team colour and a role
    from ROLE_VALUES.
    """
    from app.api_v1.events import TAK_TEAM_COLORS  # lazy: avoids a circular import
    if existing[COLOR_KEY].get(uid) in TAK_TEAM_COLORS:
        otsClient.delete_device_profile(COLOR_KEY, uid)
        del existing[COLOR_KEY][uid]
    if existing[ROLE_KEY].get(uid) in ROLE_VALUES:
        otsClient.delete_device_profile(ROLE_KEY, uid)
        del existing[ROLE_KEY][uid]


def read_profiles():
    """Return {preference_key: {eud_uid: value}} for the keys this service manages."""
    existing = {}
    for key in (COLOR_KEY, ROLE_KEY):
        response = otsClient.get_all_pages(otsClient.get_device_profiles, preference_key=key)
        results = response.get('response', {}).get('results', [])
        existing[key] = {p['eud_uid']: p.get('preference_value') for p in results if p.get('eud_uid')}
    return existing


def _delete_profiles(uid, existing, color, roles=ROLE_VALUES):
    """Delete the colour/role profiles of an EUD, but only those still holding a
    value this service writes (so values an admin set by hand are kept). roles
    narrows the role values that count as written by this service."""
    expected = {COLOR_KEY: (color,), ROLE_KEY: roles}
    for key, values in expected.items():
        if existing[key].get(uid) in values:
            otsClient.delete_device_profile(key, uid)
            del existing[key][uid]


def sync_event_team_colors():
    """Write team colour profiles for EUDs of event participants (only differences)."""
    if not SystemSettingsModel.get_setting('events_enabled', False):
        return
    now = datetime.now()
    events = _open_events(now)
    if not events:
        # Leaders (shared accounts and personal designations) have no session, so
        # their colours are removed by this pass, which keeps running for 24h after
        # an event ended. Without an open or recently ended event it does not run:
        # revoking a designation, deactivating or deleting an event removes the
        # designation colours at once (remove_ended_event_colors), a reassigned
        # shared leader account is only cleaned up while this pass runs.
        recently_ended = EventModel.query.filter(
            EventModel.validUntil >= now - timedelta(hours=24), EventModel.validUntil < now).count()
        if not recently_ended:
            return

    desired = _build_desired_state(events)
    unwanted_devices = _unwanted_device_usernames(events, desired) if events else set()
    ended = _ended_colors(events, now, desired)

    # Leader accounts that are not (or no longer) wanted: only their own colour is removed.
    # The shared leader accounts may be real people's logins too: only the roles written
    # for them are removed (Team Member by earlier versions, Team Lead, HQ for organizer teams).
    organizer_ids = {row[0] for row in EventModel.query.with_entities(EventModel.organizerTeamId).filter(
        EventModel.organizerTeamId.isnot(None)).all()}
    leader_colors = {}
    for t in EventTeamModel.query.filter(EventTeamModel.leaderUserId.isnot(None)).all():
        if t.leaderUser and t.color:
            roles = {ROLE_VALUE, ROLE_HQ if t.id in organizer_ids else ROLE_LEAD}
            _old, old_roles = leader_colors.get(t.leaderUser.username, (None, set()))
            leader_colors[t.leaderUser.username] = (t.color, old_roles | roles)

    euds = otsClient.get_all_pages(otsClient.get_euds, sort_by='id').get('response', {}).get('results', [])
    existing = read_profiles()

    for eud in euds:
        uid = eud.get('uid')
        username = eud.get('username')
        if not uid or not username:
            continue
        try:
            if username in desired:
                color, role = desired[username]
                for key, value in ((COLOR_KEY, color), (ROLE_KEY, role)):
                    if existing[key].get(uid) != value:
                        # OTS upserts on (preference_key, eud_uid)
                        otsClient.create_device_profile(
                            key, value, VALUE_CLASS,
                            enrollment=False, connection=True, active=True, eud_uid=uid)
            elif username in unwanted_devices:
                _delete_unwanted_device_profiles(uid, existing)
            elif leader_colors.get(username):
                color, roles = leader_colors[username]
                _delete_profiles(uid, existing, color, tuple(roles))
            for color, roles in sorted(ended.get(username, ())):
                _delete_profiles(uid, existing, color, roles)
        except Exception as e:
            current_app.logger.error(f"Event team colour sync failed for EUD {uid} ({username}): {e}")


def remove_event_colors_for_username(username, color, existing=None, roles=ROLE_VALUES):
    """Delete the team colour/role profiles of all EUDs belonging to username.

    Only values equal to the team colour / a role in roles are removed.
    Pass existing (from read_profiles) to avoid re-reading profiles per call.
    Returns True only if every delete succeeded.
    """
    euds = otsClient.get_all_pages(otsClient.get_euds, username=username, sort_by='id').get('response', {}).get('results', [])
    if existing is None:
        existing = read_profiles()
    ok = True
    for eud in euds:
        uid = eud.get('uid')
        if not uid or eud.get('username') != username:
            continue
        try:
            _delete_profiles(uid, existing, color, roles)
        except Exception as e:
            ok = False
            current_app.logger.error(f"Removing event colour for EUD {uid} ({username}) failed: {e}")
    return ok


def user_event_colors(user):
    """{(colour, roles)} this service can have given the user's EUDs through their
    personal leader designations and open individual sessions (of open or
    _designation_ended events only). Read it before those rows go (user delete)."""
    now = datetime.now()
    designations = EventTeamLeaderModel.query.filter_by(userId=user.id).all()
    pairs = set().union(*designation_colors(designations, now).values())
    sessions = EventSessionModel.query.filter(
        EventSessionModel.mode == 'individual', EventSessionModel.closedAt.is_(None),
        EventSessionModel.eventTeamId.isnot(None),
        db.func.lower(EventSessionModel.otsUsername) == user.username.lower()).all()
    return pairs | {(s.team.color, ROLE_VALUES) for s in sessions
                    if s.team and s.event and (_event_open(s.event, now) or _designation_ended(s.event, now))}


def remove_ended_event_colors(username, pairs):
    """After event roles ended (designation revoked, event deactivated or deleted,
    user deleted): remove the colours they gave username's EUDs, value-checked per
    (colour, roles). Skipped while the user is still given a colour (the sync pass
    writes it). The OTS part is best effort (failures are logged, never raised); a
    database error in the desired-state check propagates before OTS is touched."""
    from app.api_v1.events import TAK_TEAM_COLORS  # lazy: avoids a circular import
    pairs = {(color, roles) for color, roles in pairs if color in TAK_TEAM_COLORS}
    if not username or not pairs:
        return
    if username in _build_desired_state(_open_events(datetime.now())):
        return
    try:
        existing = read_profiles()
        for color, roles in sorted(pairs):
            if not remove_event_colors_for_username(username, color, existing, roles):
                current_app.logger.error(f"Removing event colour {color} of {username} was incomplete")
    except Exception as e:
        current_app.logger.error(f"Removing event colours of {username} failed: {e}")
