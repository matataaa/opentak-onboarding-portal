"""
Authentication API endpoints
Handles login, logout, token refresh, and password management
"""

from flask import request, jsonify, current_app
from flask_jwt_extended import (
    create_access_token,
    create_refresh_token,
    jwt_required,
    get_jwt_identity,
    get_jwt
)
from datetime import timedelta, datetime
from app.api_v1 import api_v1
from app.models import db, UserModel, UserRoleModel, PendingRegistrationModel, OnboardingCodeModel, OneTimeTokenModel
from app.ots import OTSClient, apply_group_memberships, delete_user_if_present, new_password_error
from app.rbac import SERVICE_ACCOUNT_PASSWORD_ERROR, code_hands_out_permissions, has_privileged_role, is_service_account

# Marks an approve link only mailed to administrators (token_urlsafe never contains a dot).
# A code carrying a privileged role only accepts these, so older links are refused.
ADMIN_ONLY_APPROVAL_TOKEN_PREFIX = 'adm.'
from app.exceptions import AuthenticationError, AuthorizationError, BadRequestError
from app.email import send_html_email
from markupsafe import escape
import secrets


def assign_ots_groups(username, onboarding_code, user=None):
    """
    Assign OTS groups from onboarding code to user.
    Uses direction from the group-onboarding code association (IN, OUT, or BOTH).
    The local association only gets the directions OTS accepted.
    Returns the names of the groups OTS refused (in at least one direction).
    """
    from app.ots import otsClient
    from app.models import GroupUserAssociation, GroupOnboardingCodeAssociation

    current_app.logger.info(f"assign_ots_groups called: username={username}, code={onboarding_code.name} (id={onboarding_code.id}), user={'id=' + str(user.id) if user else 'None'}")

    assocs = GroupOnboardingCodeAssociation.query.filter_by(onboardingcode_id=onboarding_code.id).all()
    current_app.logger.info(f"assign_ots_groups: found {len(assocs)} group associations for code {onboarding_code.id}")

    if not assocs:
        current_app.logger.warning(f"assign_ots_groups: no group associations found for onboarding code '{onboarding_code.name}' (id={onboarding_code.id})")
        return []

    # The registration code of an event never gives a team group of that event: players get their team at the event
    from app.api_v1.events import registration_code_team_group_ids
    event_team_groups = registration_code_team_group_ids(onboarding_code)

    failed_groups = []
    for assoc in assocs:
        group = assoc.group
        current_app.logger.info(f"assign_ots_groups: processing group '{group.name}' (id={group.id}, active={group.active}, direction={assoc.direction})")

        if group.id in event_team_groups:
            current_app.logger.warning(f"assign_ots_groups: not giving {username} group '{group.name}': it is a team group of an event whose registration code is '{onboarding_code.name}'")
            continue

        if not group.active:
            current_app.logger.info(f"assign_ots_groups: skipping inactive group {group.name}")
            continue

        if group.missing_in_ots:
            current_app.logger.warning(f"assign_ots_groups: skipping group '{group.name}' for {username}, it was not found in OTS")
            continue

        directions = ['IN', 'OUT'] if assoc.direction == 'BOTH' else [assoc.direction]

        succeeded = set()
        for direction in directions:
            try:
                otsClient.add_user_to_group(username, group.name, direction=direction)
                succeeded.add(direction)
                current_app.logger.info(f"assign_ots_groups: added {username} to OTS group '{group.name}' direction={direction}")
            except Exception as e:
                current_app.logger.error(f"assign_ots_groups: FAILED to add {username} to OTS group '{group.name}' direction={direction}: {str(e)}")

        if len(succeeded) < len(directions):
            failed_groups.append(group.name)
        if not succeeded:
            continue
        accepted = 'BOTH' if len(succeeded) == 2 else succeeded.pop()

        if user:
            try:
                existing = GroupUserAssociation.query.filter_by(group_id=group.id, user_id=user.id).first()
                if not existing:
                    user_assoc = GroupUserAssociation(group_id=group.id, user_id=user.id, direction=accepted)
                    db.session.add(user_assoc)
                    current_app.logger.info(f"assign_ots_groups: created local GroupUserAssociation for user {user.id} -> group {group.id}")
                else:
                    # OTS adds memberships additively, so keep the union of both directions
                    merged = existing.direction if existing.direction == accepted else 'BOTH'
                    if merged != existing.direction:
                        current_app.logger.info(f"assign_ots_groups: direction for user {user.id} -> group {group.id} {existing.direction} -> {merged}")
                        existing.direction = merged
                    else:
                        current_app.logger.info(f"assign_ots_groups: local association already exists for user {user.id} -> group {group.id}")
            except Exception as e:
                current_app.logger.error(f"assign_ots_groups: FAILED to create local association: {str(e)}")

    if failed_groups:
        current_app.logger.warning(f"assign_ots_groups: OTS refused groups for {username}: {', '.join(failed_groups)}")
    return failed_groups


def get_frontend_url():
    """The configured public URL, for links that leave the current request (emails)."""
    return current_app.config.get('FRONTEND_URL', 'http://localhost:5000').rstrip('/')


@api_v1.route('/auth/login', methods=['POST'])
def login():
    """
    Authenticate user with OTS and return JWT tokens

    Request body:
    {
        "username": "string",
        "password": "string"
    }

    Response:
    {
        "access_token": "string",
        "refresh_token": "string",
        "user": {
            "id": "int",
            "username": "string",
            "email": "string",
            "callsign": "string",
            "roles": ["string"]
        }
    }
    """
    data = request.get_json()

    if not data or not data.get('username') or not data.get('password'):
        return jsonify({'error': 'Username and password are required'}), 400

    # OTS matches usernames case-insensitively at login, while portal usernames
    # are stored lowercase: normalise so "Enzo" finds the existing "enzo" user
    username = data['username'].strip().lower()
    password = data['password']

    try:
        # Authenticate with OTS
        ots = OTSClient(current_app.config['OTS_URL'], username, password)
        ots_profile = ots.get_me()

        if not ots_profile:
            return jsonify({'error': 'Invalid username or password'}), 401

        # Extract response data from OTS profile
        ots_data = ots_profile.get('response', {})

        # Portal usernames are lowercase, but OTS looks accounts up by exact name:
        # an OTS account with capitals would drift from its local user, so refuse it
        ots_username = ots_data.get('username') if isinstance(ots_data, dict) else None
        if isinstance(ots_username, str) and ots_username and ots_username != ots_username.lower():
            current_app.logger.warning(
                f"Login: refused OTS account '{ots_username}': username contains capital letters"
            )
            return jsonify({
                'error': 'Your TAK server account name contains capital letters, which the portal '
                         'does not support. Ask an administrator to recreate it in lowercase.',
                'code': 'ots_username_not_lowercase'
            }), 403

        # Get or create local user
        from app.models import db
        user = UserModel.get_user_by_username(username)
        if not user:
            # Create user if doesn't exist locally
            user = UserModel.create_user(
                username=username,
                email=ots_data.get('email', ''),
                firstname=ots_data.get('firstName', ''),
                lastname=ots_data.get('lastName', ''),
                callsign=ots_data.get('callsign', username)
            )

        # Sync roles from OTS - ADD roles from OTS but keep existing local roles
        # This allows portal-managed roles to persist while still syncing OTS roles
        # IMPORTANT: We only ADD roles from OTS, never remove existing local roles
        # OTS returns roles as array of objects with 'name' property
        ots_roles_data = ots_data.get('roles', [])
        ots_roles = [role['name'] for role in ots_roles_data if isinstance(role, dict) and 'name' in role]
        current_app.logger.info(f"Login: User {username} - OTS roles: {ots_roles}")
        current_app.logger.info(f"Login: User {username} - Current local roles: {[r.name for r in user.roles]}")

        # Add OTS roles if they don't already exist
        for role_name in ots_roles:
            role = UserRoleModel.get_role_by_name(role_name)

            # Create role if it doesn't exist in local database
            if not role:
                current_app.logger.info(f"Login: Creating role {role_name} from OTS")
                # Generate display name by capitalizing (e.g., "user" -> "User")
                display_name = role_name.replace('_', ' ').title()
                role = UserRoleModel.create_role(name=role_name, description=f"Auto-created from OTS", display_name=display_name)

                # Check if role creation failed
                if isinstance(role, dict) and 'error' in role:
                    current_app.logger.error(f"Login: Failed to create role {role_name}: {role['error']}")
                    continue

                current_app.logger.info(f"Login: Created role {role_name}")

            # Add role to user if not already assigned
            if role and role not in user.roles:
                user.roles.append(role)
                db.session.add(user)
                db.session.commit()
                current_app.logger.info(f"Login: Added role {role_name} to user {username}")

        # Sync groups from OTS
        from app.models import OTSGroupModel
        from app.api_v1.events import EVENT_GROUP_RE
        ots_groups_data = ots_data.get('groups')
        # Only a groups list is a full picture; without one nothing is removed below
        groups_listed = isinstance(ots_groups_data, list)
        if not groups_listed:
            ots_groups_data = []
        # group_memberships carries the direction per membership (older OTS versions lack it)
        ots_memberships = ots_data.get('group_memberships')
        ots_directions = None
        if isinstance(ots_memberships, list):
            ots_directions = {}
            for membership in ots_memberships:
                if not isinstance(membership, dict) or membership.get('direction') not in ('IN', 'OUT'):
                    continue
                name = membership.get('group_name')
                seen = ots_directions.get(name)
                ots_directions[name] = membership['direction'] if seen in (None, membership['direction']) else 'BOTH'
        # Sides an event added in OTS (event_group_grants, addedInOts) are not permanent
        # memberships: they get no local row and do not count as listed by OTS, unless a
        # local row already holds that side (a membership an admin gave). Otherwise they
        # would outlive the event in the portal.
        from app.models import GroupUserAssociation
        from app.api_v1.events import event_only_sides, local_group_sides
        event_only = event_only_sides(user.id, local_group_sides(user.id))

        def non_event_sides(name):
            """The sides OTS lists for this user in group name, minus the event-only ones."""
            direction = ots_directions.get(name) if ots_directions is not None else None
            return ({'IN', 'OUT'} if direction in (None, 'BOTH') else {direction}) - event_only.get(name, set())

        if ots_groups_data:
            current_app.logger.info(f"Login: User {username} - OTS groups: {ots_groups_data}")
            for group_data in ots_groups_data:
                group_name = group_data.get('name') if isinstance(group_data, dict) else str(group_data)
                if not group_name or EVENT_GROUP_RE.match(group_name):
                    continue  # portal-managed per-event groups stay out of the portal
                remaining = non_event_sides(group_name)
                if not remaining:
                    continue  # only an event gives this membership
                group = OTSGroupModel.get_by_name(group_name)
                if not group:
                    group = OTSGroupModel.create_group(name=group_name, description="Auto-created from OTS")
                    if isinstance(group, dict) and 'error' in group:
                        current_app.logger.error(f"Login: Failed to create group {group_name}: {group['error']}")
                        continue
                if group.missing_in_ots:
                    # OTS reports the group again, so it exists
                    group.ots_missing_since = None
                ots_direction = ots_directions.get(group_name) if ots_directions is not None else None
                if group_name in event_only:
                    ots_direction = 'BOTH' if remaining == {'IN', 'OUT'} else next(iter(remaining))
                if group and group not in user.ots_groups:
                    login_assoc = GroupUserAssociation(group_id=group.id, user_id=user.id, direction=ots_direction or 'BOTH')
                    db.session.add(login_assoc)
                    current_app.logger.info(f"Login: Added group {group_name} to user {username}")
                elif group and ots_direction:
                    login_assoc = GroupUserAssociation.query.filter_by(group_id=group.id, user_id=user.id).first()
                    if login_assoc and login_assoc.direction != ots_direction:
                        current_app.logger.info(f"Login: Direction of group {group_name} for user {username} {login_assoc.direction} -> {ots_direction}")
                        login_assoc.direction = ots_direction

        if groups_listed:
            # Mirror removals: drop memberships OTS no longer lists for this user
            ots_group_names = {
                g.get('name') if isinstance(g, dict) else str(g) for g in ots_groups_data}
            if isinstance(ots_memberships, list):
                ots_group_names.update(
                    m.get('group_name') for m in ots_memberships if isinstance(m, dict))
            # A group OTS lists only through event-added sides counts as not listed
            ots_group_names = {n for n in ots_group_names if n not in event_only or non_event_sides(n)}
            for login_assoc in GroupUserAssociation.query.filter_by(user_id=user.id).all():
                group = login_assoc.group
                if (group.name in ots_group_names or EVENT_GROUP_RE.match(group.name)
                        or group.missing_in_ots):
                    continue
                db.session.delete(login_assoc)
                current_app.logger.info(f"Login: Removed group {group.name} from user {username}, OTS no longer lists it")

        # Commit the changes
        db.session.commit()

        # Refresh user to get latest state
        db.session.refresh(user)
        current_app.logger.info(f"Login: User {username} final roles after sync: {[r.name for r in user.roles]}")

        # Create JWT tokens (identity must be string for Flask-JWT-Extended)
        access_token = create_access_token(
            identity=str(user.id),
            additional_claims={
                'username': user.username,
                'roles': [role.name for role in user.roles]
            },
            expires_delta=timedelta(hours=12)
        )

        refresh_token = create_refresh_token(
            identity=str(user.id),
            expires_delta=timedelta(days=30)
        )

        # Check if user needs to complete their profile (missing email or callsign)
        needs_profile_completion = not user.email or not user.callsign

        return jsonify({
            'access_token': access_token,
            'refresh_token': refresh_token,
            'needs_profile_completion': needs_profile_completion,
            'user': {
                'id': user.id,
                'username': user.username,
                'email': user.email,
                'firstName': user.firstName,
                'lastName': user.lastName,
                'callsign': user.callsign,
                'roles': [{'name': role.name, 'displayName': role.display_name} for role in user.roles],
                'expiryDate': user.expiryDate.isoformat() if user.expiryDate else None,
                'has_password': user.has_password if user.has_password is not None else True
            }
        }), 200

    except ConnectionError as e:
        current_app.logger.error(f"Login error: OTS server unreachable: {str(e)}")
        return jsonify({'error': 'Cannot connect to TAK server. Please try again later.'}), 503
    except Exception as e:
        current_app.logger.error(f"Login error: {str(e)}")
        # Return user-friendly error message
        return jsonify({'error': 'Invalid username or password'}), 401


@api_v1.route('/auth/refresh', methods=['POST'])
@jwt_required(refresh=True)
def refresh():
    """
    Refresh access token using refresh token

    Response:
    {
        "access_token": "string"
    }
    """
    current_user_id = get_jwt_identity()
    # Convert to int since JWT identity is stored as string
    user = UserModel.get_user_by_id(int(current_user_id))

    if not user:
        return jsonify({'error': 'User not found'}), 404

    jwt_data = get_jwt()
    is_leader_session = jwt_data.get('event_leader_team') is not None
    claims = {
        'username': user.username,
        # Leader sessions never carry the shared account's real DB roles.
        'roles': [] if is_leader_session else [role.name for role in user.roles]
    }

    # Propagate impersonation claims through token refresh
    if jwt_data.get('impersonated_by'):
        claims['impersonated_by'] = jwt_data['impersonated_by']
        claims['impersonated_by_username'] = jwt_data.get('impersonated_by_username', '')

    # A kiosk session is a short-lived, shared-terminal session. Refreshing it
    # must keep the kiosk_session claim and the short kiosk lifetime; otherwise
    # a kiosk refresh token could be exchanged for a 12-hour general session.
    expires_delta = timedelta(hours=12)
    if jwt_data.get('kiosk_session'):
        from app.models import SystemSettingsModel
        claims['kiosk_session'] = True
        # Kiosk sessions never carry the user's roles.
        claims['roles'] = []
        timeout_str = SystemSettingsModel.get_setting('kiosk_session_timeout_minutes', '10')
        try:
            expires_delta = timedelta(minutes=int(timeout_str))
        except (ValueError, TypeError):
            expires_delta = timedelta(minutes=10)
        # Never outlive the kiosk refresh token, so repeated refreshes cannot
        # stretch the session past its original kiosk lifetime.
        import time
        remaining = int(jwt_data['exp']) - int(time.time())
        expires_delta = min(expires_delta, timedelta(seconds=max(0, remaining)))

    # A bounded event-leader session keeps its scope claims and can never be
    # refreshed past its original hard expiry (event_leader_until, UTC epoch).
    if jwt_data.get('event_leader_team') is not None:
        import time
        claims['event_leader_team'] = jwt_data['event_leader_team']
        claims['event_leader_event'] = jwt_data.get('event_leader_event')
        claims['event_leader_until'] = jwt_data.get('event_leader_until')
        claims['event_leader_link'] = jwt_data.get('event_leader_link')
        claims['event_leader_link_version'] = jwt_data.get('event_leader_link_version')
        claims['event_leader_link_nonce'] = jwt_data.get('event_leader_link_nonce')
        claims['event_leader_session'] = jwt_data.get('event_leader_session')
        remaining = int(jwt_data.get('event_leader_until') or 0) - int(time.time())
        if remaining <= 0:
            return jsonify({'error': 'Session expired'}), 401
        expires_delta = timedelta(seconds=min(remaining, 12 * 3600))

    access_token = create_access_token(
        identity=str(user.id),
        additional_claims=claims,
        expires_delta=expires_delta
    )

    return jsonify({'access_token': access_token}), 200


@api_v1.route('/auth/impersonate/<int:user_id>', methods=['POST'])
@jwt_required()
def impersonate_user(user_id):
    """
    Impersonate another user (administrator only).
    Creates JWT tokens for the target user with impersonation claims.
    """
    from app.rbac import has_permission

    if not has_permission('users.impersonate'):
        return jsonify({'error': 'Only administrators can impersonate users'}), 403

    admin_user_id = int(get_jwt_identity())
    if admin_user_id == user_id:
        return jsonify({'error': 'Cannot impersonate yourself'}), 400

    admin_user = UserModel.get_user_by_id(admin_user_id)
    target_user = UserModel.get_user_by_id(user_id)
    if not target_user:
        return jsonify({'error': 'User not found'}), 404

    current_app.logger.info(f"Admin {admin_user.username} (id={admin_user_id}) impersonating user {target_user.username} (id={user_id})")

    claims = {
        'username': target_user.username,
        'roles': [role.name for role in target_user.roles],
        'impersonated_by': admin_user_id,
        'impersonated_by_username': admin_user.username,
    }

    access_token = create_access_token(
        identity=str(target_user.id),
        additional_claims=claims,
        expires_delta=timedelta(hours=12)
    )

    refresh_token = create_refresh_token(
        identity=str(target_user.id),
        additional_claims={
            'impersonated_by': admin_user_id,
            'impersonated_by_username': admin_user.username,
        },
        expires_delta=timedelta(days=30)
    )

    return jsonify({
        'access_token': access_token,
        'refresh_token': refresh_token,
        'user': {
            'id': target_user.id,
            'username': target_user.username,
            'email': target_user.email,
            'firstName': target_user.firstName,
            'lastName': target_user.lastName,
            'callsign': target_user.callsign,
            'roles': [{'name': role.name, 'displayName': role.display_name} for role in target_user.roles],
            'expiryDate': target_user.expiryDate.isoformat() if target_user.expiryDate else None,
            'has_password': target_user.has_password if target_user.has_password is not None else True
        }
    }), 200


@api_v1.route('/auth/complete-profile', methods=['POST'])
@jwt_required()
def complete_profile():
    """
    Complete user profile with missing email and/or callsign.
    Used for users created via OTS who don't have these fields set.

    Request body:
    {
        "email": "string" (optional if already set),
        "callsign": "string" (optional if already set)
    }

    Response:
    {
        "message": "Profile updated successfully",
        "user": { ... }
    }
    """
    from app.models import db

    current_user_id = get_jwt_identity()
    user = UserModel.get_user_by_id(int(current_user_id))

    if not user:
        return jsonify({'error': 'User not found'}), 404

    data = request.get_json()
    if not data:
        return jsonify({'error': 'No data provided'}), 400

    email = data.get('email', '').strip()
    callsign = data.get('callsign', '').strip()

    # Validate email if provided and user doesn't already have one
    if email and not user.email:
        # Check for duplicate email
        existing_user = UserModel.query.filter(
            UserModel.email == email,
            UserModel.id != user.id
        ).first()
        if existing_user:
            return jsonify({'error': 'Email address is already in use'}), 400
        user.email = email

    # Validate callsign if provided and user doesn't already have one
    if callsign and not user.callsign:
        user.callsign = callsign

    # Check if profile is still incomplete
    if not user.email:
        return jsonify({'error': 'Email is required'}), 400
    if not user.callsign:
        return jsonify({'error': 'Callsign is required'}), 400

    db.session.commit()

    return jsonify({
        'message': 'Profile updated successfully',
        'user': {
            'id': user.id,
            'username': user.username,
            'email': user.email,
            'firstName': user.firstName,
            'lastName': user.lastName,
            'callsign': user.callsign,
            'roles': [{'name': role.name, 'displayName': role.display_name} for role in user.roles],
            'expiryDate': user.expiryDate.isoformat() if user.expiryDate else None
        }
    }), 200


@api_v1.route('/auth/me', methods=['GET'])
@jwt_required()
def get_current_user():
    """
    Get current authenticated user profile

    Response:
    {
        "id": "int",
        "username": "string",
        "email": "string",
        "callsign": "string",
        "roles": ["string"],
        ...
    }
    """
    current_user_id = get_jwt_identity()
    # Convert to int since JWT identity is stored as string
    user = UserModel.get_user_by_id(int(current_user_id))

    if not user:
        return jsonify({'error': 'User not found'}), 404

    # Event-leader sessions share one real account: expose only what the SPA
    # header needs, never the account's profile data or real roles.
    if get_jwt().get('event_leader_team') is not None:
        return jsonify({
            'id': user.id,
            'username': user.username,
            'roles': [],
            'has_password': True,
            'language': user.language or 'en'
        }), 200

    response = {
        'id': user.id,
        'username': user.username,
        'email': user.email,
        'firstName': user.firstName,
        'lastName': user.lastName,
        'callsign': user.callsign,
        'roles': [{'name': role.name, 'displayName': role.display_name} for role in user.roles],
        'expiryDate': user.expiryDate.isoformat() if user.expiryDate else None,
        'onboardedBy': user.onboardedBy,
        'has_password': user.has_password if user.has_password is not None else True,
        'language': user.language or 'en'
    }

    # Include impersonation info if present in JWT
    jwt_data = get_jwt()
    if jwt_data.get('impersonated_by'):
        response['impersonatedBy'] = jwt_data['impersonated_by']
        response['impersonatedByUsername'] = jwt_data.get('impersonated_by_username', '')

    return jsonify(response), 200


@api_v1.route('/auth/register', methods=['POST'])
def register():
    """
    Register a new user with onboarding code (creates pending registration and sends verification email)

    Request body:
    {
        "username": "string",
        "password": "string",
        "email": "string",
        "firstName": "string",
        "lastName": "string",
        "callsign": "string",
        "onboardingCode": "string",
        "language": "string (optional: en, nl or de)"
    }
    """
    from app.models import OnboardingCodeModel, PendingRegistrationModel
    from datetime import datetime

    data = request.get_json()

    # Validate required fields
    required_fields = ['username', 'password', 'email', 'firstName', 'lastName', 'callsign', 'onboardingCode']
    for field in required_fields:
        if not data.get(field):
            return jsonify({'error': f'{field} is required'}), 400

    # Convert username to lowercase and remove spaces
    username = data['username'].lower().strip()

    # Initial profile language of the new account (the UI language used to register)
    language = data.get('language') if data.get('language') in ('en', 'nl', 'de') else None

    # Validate username format (only letters and numbers - no spaces, underscores, periods, or hyphens)
    import re
    username_pattern = r'^[a-z0-9]+$'
    if not re.match(username_pattern, username):
        return jsonify({'error': 'Username can only contain letters and numbers (no spaces, underscores, or periods)'}), 400

    # Validate username length
    if len(username) < 3 or len(username) > 32:
        return jsonify({'error': 'Username must be between 3 and 32 characters'}), 400

    # Validate email format (basic check)
    if '@' not in data['email'] or '.' not in data['email']:
        return jsonify({'error': 'Invalid email format'}), 400

    password_error = new_password_error(data['password'])
    if password_error:
        return jsonify({'error': password_error}), 400

    # Check for duplicate username in existing users
    existing_user = UserModel.get_user_by_username(username)
    if existing_user:
        return jsonify({'error': 'Username already exists'}), 409

    # Check for duplicate email in existing users
    existing_email = UserModel.query.filter_by(email=data['email']).first()
    if existing_email:
        return jsonify({'error': 'Email already registered'}), 409

    # Check for duplicate in pending registrations
    pending_username = PendingRegistrationModel.query.filter_by(username=username).first()
    if pending_username:
        return jsonify({'error': 'Username already pending verification'}), 409

    pending_email = PendingRegistrationModel.query.filter_by(email=data['email']).first()
    if pending_email:
        return jsonify({'error': 'Email already pending verification'}), 409

    # Validate onboarding code
    onboarding_code = OnboardingCodeModel.get_onboarding_code_by_code(data['onboardingCode'])
    if not onboarding_code:
        return jsonify({'error': 'Invalid onboarding code'}), 400

    # Check if code is not active yet
    if onboarding_code.validFrom and onboarding_code.validFrom > datetime.now():
        return jsonify({'error': 'Onboarding code is not active yet'}), 400

    # Check if code is expired
    if onboarding_code.expiryDate and onboarding_code.expiryDate < datetime.now():
        return jsonify({'error': 'Onboarding code has expired'}), 400

    # Check if code has reached max uses
    if onboarding_code.maxUses and onboarding_code.uses >= onboarding_code.maxUses:
        return jsonify({'error': 'Onboarding code has reached maximum uses'}), 400

    try:
        # Check if auto-approve is enabled on the onboarding code
        auto_approve = onboarding_code.autoApprove
        current_app.logger.info(f"Onboarding code '{onboarding_code.name}' auto-approve: {auto_approve}")

        if auto_approve:
            current_app.logger.info("Auto-approve is ENABLED on onboarding code - will create user directly")
            # Auto-approve: Create user directly without email verification
            from app.ots import OTSClient
            from app.models import UserRoleModel

            # Create user in OTS
            current_app.logger.info(f"Connecting to OTS at {current_app.config['OTS_URL']}")
            ots = OTSClient(current_app.config['OTS_URL'], current_app.config['OTS_USERNAME'], current_app.config['OTS_PASSWORD'])

            # Prepare roles from onboarding code - OTS only supports 'user' and 'administrator'
            ots_roles = ['user']  # Default role
            if onboarding_code.roles:
                if has_privileged_role(onboarding_code):
                    ots_roles = ['administrator']
                else:
                    ots_roles = ['user']

            # Create user in OTS
            try:
                current_app.logger.info(f"Creating user {username} in OTS with roles {ots_roles}")
                ots_response = ots.create_user(
                    username=username,
                    password=data['password'],
                    roles=ots_roles
                )
                current_app.logger.info(f"OTS user creation successful")
            except Exception as e:
                error_msg = str(e)
                current_app.logger.error(f"OTS user creation failed: {error_msg}")
                if 'can contain only' in error_msg.lower() or 'username' in error_msg.lower():
                    return jsonify({
                        'error': 'Username contains invalid characters. Username can only contain letters and numbers.'
                    }), 400
                # Return error instead of raising to avoid 500
                return jsonify({
                    'error': f'Failed to create user in TAK server. Please try again or contact administrator.'
                }), 500

            # Create user in local database
            expiry_date = onboarding_code.userExpiryDate if onboarding_code.userExpiryDate else None

            user = UserModel.create_user(
                username=username,
                email=data['email'],
                firstname=data['firstName'],
                lastname=data['lastName'],
                callsign=data['callsign'],
                expirydate=expiry_date,
                onboardedby=onboarding_code.onboardContactId
            )

            if isinstance(user, dict) and 'error' in user:
                return jsonify({'error': 'User already exists'}), 409

            # Mark email as verified (auto-approved)
            user.emailVerified = True

            # Initial profile language from the UI language used to register
            if language:
                user.language = language

            # Add roles from onboarding code
            for role in onboarding_code.roles:
                user.roles.append(role)

            # Assign OTS groups from onboarding code
            assign_ots_groups(username, onboarding_code, user)
            from app.api_v1.events import record_event_registration
            record_event_registration(username, onboarding_code)

            # Increment onboarding code uses
            onboarding_code.uses += 1

            # Commit all changes
            from app.models import db
            db.session.commit()
            from app.api_v1.events import apply_registration_memberships
            apply_registration_memberships(username)

            # Send welcome email (not verification email)
            try:
                frontend_url = get_frontend_url()

                welcome_message = f"""Welcome to OpenTAK, {escape(user.firstName)}!

Your account has been created and is now active. You can now start using the OpenTAK Portal.

Your Account Details:
- Username: {escape(user.username)}
- Email: {escape(user.email)}
- Callsign: {escape(user.callsign)}

Getting Started:
1. Login to the portal at {frontend_url}/login
2. Download your TAK certificates from your dashboard
3. Configure your TAK devices with your certificates
4. Join the network and start collaborating!

Need Help?
If you have any questions or need assistance, please contact your onboard coordinator or visit our help center.

Welcome aboard!
The OpenTAK Team"""

                send_html_email(
                    subject='Welcome to OpenTAK Portal!',
                    recipients=[user.email],
                    message=welcome_message,
                    title='Welcome to OpenTAK!',
                    link_url=f"{frontend_url}/login",
                    link_title='Login to Portal'
                )
            except Exception as e:
                current_app.logger.error(f"Failed to send welcome email: {str(e)}")

            # Send notification to admins about new completed registration
            try:
                from app.notifications import notify_admin_new_registration
                notify_admin_new_registration(
                    username=user.username,
                    email=user.email,
                    first_name=user.firstName,
                    last_name=user.lastName,
                    callsign=user.callsign
                )
            except Exception as e:
                current_app.logger.error(f"Failed to send admin notification: {str(e)}")

            current_app.logger.info(f"Auto-approved registration for {username} ({data['email']})")

            return jsonify({
                'message': 'Registration successful! Your account is now active. You can log in.',
                'email': data['email'],
                'auto_approved': True
            }), 201

        # Check if approval workflow is required
        require_approval = onboarding_code.requireApproval
        current_app.logger.info(f"Onboarding code '{onboarding_code.name}' require-approval: {require_approval}")

        if require_approval:
            current_app.logger.info("Require-approval is ENABLED on onboarding code - will send approval emails")
            # Approval flow: Create pending registration and send approval emails to approvers

            # Generate verification and approval tokens
            verification_token = secrets.token_urlsafe(48)
            administrators_only = code_hands_out_permissions(onboarding_code)
            approval_token = (ADMIN_ONLY_APPROVAL_TOKEN_PREFIX if administrators_only else '') + secrets.token_urlsafe(48)

            # Set expiration (7 days for approval flow to give approvers time)
            expires_at = datetime.now() + timedelta(days=7)

            # Create pending registration with pending_approval status
            from app.models import db
            pending = PendingRegistrationModel(
                username=username,
                email=data['email'],
                password=data['password'],
                firstName=data['firstName'],
                lastName=data['lastName'],
                callsign=data['callsign'],
                language=language,
                onboarding_code_id=onboarding_code.id,
                verification_token=verification_token,
                approval_token=approval_token,
                approval_status='pending_approval',
                expires_at=expires_at
            )
            db.session.add(pending)
            db.session.commit()

            if not pending:
                return jsonify({'error': 'Failed to create pending registration'}), 500

            # Get frontend URL
            frontend_url = get_frontend_url()

            # Build approval/rejection links
            approve_link = f"{frontend_url}/api/v1/registration/approve/{approval_token}"
            reject_link = f"{frontend_url}/api/v1/registration/reject/{approval_token}"

            # Get approvers from the approver role
            approver_emails = set()

            # The link creates the account without a login, so it cannot check who clicks it: for an account with
            # permissions only administrators get it. Other approvers use /approvals, which checks their level.
            if administrators_only:
                from app.models import UserRoleModel
                admin_role = UserRoleModel.get_role_by_name('administrator')
                for user in (admin_role.users if admin_role else []):
                    if user.email:
                        approver_emails.add(user.email)
                        current_app.logger.info(f"Adding admin as approver: {user.username} ({user.email})")
            elif onboarding_code.approverRole:
                for user in onboarding_code.approverRole.users:
                    if user.email:
                        approver_emails.add(user.email)
                        current_app.logger.info(f"Adding approver from role '{onboarding_code.approverRole.name}': {user.username} ({user.email})")

            # If no approver role set or no emails in that role, fall back to administrators
            if not approver_emails and not administrators_only:
                current_app.logger.info("No approvers with email found, falling back to administrators")
                from app.models import UserRoleModel
                # Case-insensitive search for administrator role
                admin_role = UserRoleModel.query.filter(
                    db.func.lower(UserRoleModel.name) == 'administrator'
                ).first()
                if admin_role:
                    for user in admin_role.users:
                        if user.email:
                            approver_emails.add(user.email)
                            current_app.logger.info(f"Adding admin as approver: {user.username} ({user.email})")

            if not approver_emails:
                current_app.logger.error("No approvers with email addresses found for onboarding code with requireApproval enabled")
                PendingRegistrationModel.delete_by_id(pending.id)
                return jsonify({'error': 'No approvers with email addresses configured. Approvers must have an email address set.'}), 500

            # Send approval emails to all approvers
            approval_message = f"""A new user registration requires your approval:

Registration Details:
- Username: {escape(username)}
- Name: {escape(data['firstName'])} {escape(data['lastName'])}
- Email: {escape(data['email'])}
- Callsign: {escape(data['callsign'])}
- Onboarding Code: {escape(onboarding_code.name)}

Please click one of the buttons below to approve or reject this registration:

APPROVE: {approve_link}

REJECT: {reject_link}

This request will expire in 7 days.

Note: Clicking "Approve" will create the user account immediately. Clicking "Reject" will delete the registration request."""

            try:
                for approver_email in approver_emails:
                    send_html_email(
                        subject=f'Approval Required: New Registration for {username}',
                        recipients=[approver_email],
                        message=approval_message,
                        title='Registration Approval Required',
                        link_url=approve_link,
                        link_title='Approve Registration'
                    )
                    current_app.logger.info(f"Approval email sent to {approver_email}")
            except Exception as e:
                current_app.logger.error(f"Failed to send approval email: {str(e)}")
                PendingRegistrationModel.delete_by_id(pending.id)
                return jsonify({'error': f'Failed to send approval emails: {str(e)}'}), 500

            # Send notification to the registrant
            try:
                pending_message = f"""Hello {escape(data['firstName'])},

Thank you for registering with OpenTAK Portal!

Your registration is now pending approval. An administrator will review your request and you will receive an email once it has been approved or rejected.

Your registration details:
- Username: {escape(username)}
- Callsign: {escape(data['callsign'])}
- Email: {escape(data['email'])}

If you have any questions, please contact your administrator.

Thank you for your patience!"""

                send_html_email(
                    subject='Registration Pending Approval - OpenTAK Portal',
                    recipients=[data['email']],
                    message=pending_message,
                    title='Registration Pending Approval'
                )
            except Exception as e:
                current_app.logger.error(f"Failed to send pending notification email: {str(e)}")

            current_app.logger.info(f"Registration pending approval for {username} ({data['email']})")

            return jsonify({
                'message': 'Registration submitted! Your request is pending approval. You will receive an email once approved.',
                'email': data['email'],
                'pending_approval': True
            }), 201

        # Standard flow: Create pending registration and send verification email
        current_app.logger.info(f"Using STANDARD flow (auto_approve={auto_approve}, require_approval={require_approval}) - creating pending registration")
        # Generate verification token (64 characters)
        verification_token = secrets.token_urlsafe(48)

        # Set expiration (24 hours from now)
        expires_at = datetime.now() + timedelta(hours=24)

        # Create pending registration
        pending = PendingRegistrationModel.create_pending_registration(
            username=username,
            email=data['email'],
            password=data['password'],  # Store temporarily
            first_name=data['firstName'],
            last_name=data['lastName'],
            callsign=data['callsign'],
            onboarding_code_id=onboarding_code.id,
            verification_token=verification_token,
            expires_at=expires_at,
            language=language
        )

        if not pending:
            return jsonify({'error': 'Failed to create pending registration'}), 500

        # Send verification email to user
        try:
            frontend_url = get_frontend_url()

            verification_link = f"{frontend_url}/verify-email?token={verification_token}"

            welcome_message = f"""Hello {escape(data['firstName'])} {escape(data['lastName'])},

Thank you for registering with OpenTAK Onboarding Portal!

To complete your registration, please verify your email address by clicking the link below:

{verification_link}

This link will expire in 24 hours.

Your registration details:
- Username: {escape(data['username'])}
- Callsign: {escape(data['callsign'])}
- Email: {escape(data['email'])}

If you did not request this registration, please ignore this email.

Welcome to the team!"""

            send_html_email(
                subject='Verify Your Email - OpenTAK Portal',
                recipients=[data['email']],
                message=welcome_message,
                title='Welcome! Please Verify Your Email',
                link_url=verification_link,
                link_title='Verify Email Address'
            )

            current_app.logger.info(f"Verification email sent to {data['email']} for user {data['username']}")

            # Send notification to admins about pending registration
            from app.notifications import notify_admin_pending_registration
            notify_admin_pending_registration(
                username=username,
                email=data['email'],
                first_name=data['firstName'],
                last_name=data['lastName'],
                callsign=data['callsign']
            )

        except Exception as e:
            current_app.logger.error(f"Failed to send verification email: {str(e)}")
            # Delete pending registration if email fails
            PendingRegistrationModel.delete_by_id(pending.id)
            return jsonify({'error': f'Failed to send verification email: {str(e)}'}), 500

        return jsonify({
            'message': 'Registration initiated. Please check your email to verify your account.',
            'email': data['email']
        }), 201

    except Exception as e:
        current_app.logger.error(f"Registration failed: {str(e)}")
        return jsonify({'error': f'Registration failed: {str(e)}'}), 400


@api_v1.route('/auth/verify-email', methods=['POST'])
def verify_email():
    """
    Verify email and complete user registration

    Request body:
    {
        "token": "string"
    }
    """
    from app.models import PendingRegistrationModel, OnboardingCodeModel
    from datetime import datetime

    data = request.get_json()
    token = data.get('token')

    if not token:
        return jsonify({'error': 'Verification token is required'}), 400

    try:
        # Find pending registration
        pending = PendingRegistrationModel.get_by_token(token)

        if not pending:
            return jsonify({'error': 'Invalid verification token'}), 400

        # Check if expired
        if pending.expires_at < datetime.now():
            PendingRegistrationModel.delete_by_id(pending.id)
            return jsonify({'error': 'Verification link has expired. Please register again.'}), 400

        # Get onboarding code
        onboarding_code = OnboardingCodeModel.get_onboarding_code_by_id(pending.onboarding_code_id)
        if not onboarding_code:
            return jsonify({'error': 'Onboarding code no longer valid'}), 400

        # Double-check for duplicates before creating
        if UserModel.get_user_by_username(pending.username):
            PendingRegistrationModel.delete_by_id(pending.id)
            return jsonify({'error': 'Username already exists'}), 409

        if UserModel.query.filter_by(email=pending.email).first():
            PendingRegistrationModel.delete_by_id(pending.id)
            return jsonify({'error': 'Email already registered'}), 409

        # Create user in OTS
        ots = OTSClient(current_app.config['OTS_URL'], current_app.config['OTS_USERNAME'], current_app.config['OTS_PASSWORD'])

        # Prepare roles from onboarding code - OTS only supports 'user' and 'administrator'
        ots_roles = ['user']  # Default role
        if onboarding_code.roles:
            # Filter roles to only include those that exist in OTS
            allowed_ots_roles = ['user', 'administrator']

            # Check if any role maps to administrator
            if has_privileged_role(onboarding_code):
                ots_roles = ['administrator']
            else:
                # Default to user for any other role
                ots_roles = ['user']

            current_app.logger.info(f"Mapped onboarding code roles {[r.name for r in onboarding_code.roles]} to OTS roles {ots_roles}")

        # Create user in OTS with username, password, and roles
        try:
            ots_response = ots.create_user(
                username=pending.username,
                password=pending.password,
                roles=ots_roles
            )
        except Exception as e:
            # Check if it's a username validation error
            error_msg = str(e)
            if 'can contain only' in error_msg.lower() or 'username' in error_msg.lower():
                PendingRegistrationModel.delete_by_id(pending.id)
                return jsonify({
                    'error': 'Username contains invalid characters. Username can only contain letters and numbers (no spaces, underscores, or periods). Please register again with a valid username.'
                }), 400
            # Re-raise other errors
            raise

        # Create user in local database
        expiry_date = onboarding_code.userExpiryDate if onboarding_code.userExpiryDate else None

        user = UserModel.create_user(
            username=pending.username,
            email=pending.email,
            firstname=pending.firstName,
            lastname=pending.lastName,
            callsign=pending.callsign,
            expirydate=expiry_date,
            onboardedby=onboarding_code.onboardContactId
        )

        # Check if user creation failed
        if isinstance(user, dict) and 'error' in user:
            return jsonify({'error': f'User already exists'}), 409

        # Mark email as verified
        user.emailVerified = True

        # Initial profile language captured at registration
        if pending.language:
            user.language = pending.language

        # Add roles from onboarding code
        for role in onboarding_code.roles:
            user.roles.append(role)

        # Assign OTS groups from onboarding code
        assign_ots_groups(pending.username, onboarding_code, user)
        from app.api_v1.events import record_event_registration
        record_event_registration(pending.username, onboarding_code)

        # Increment onboarding code uses
        onboarding_code.uses += 1

        # Commit all changes
        from app.models import db
        db.session.commit()
        from app.api_v1.events import apply_registration_memberships
        apply_registration_memberships(pending.username)

        # Delete pending registration
        PendingRegistrationModel.delete_by_id(pending.id)

        # Send welcome email to new user
        try:
            frontend_url = get_frontend_url()

            welcome_message = f"""Welcome to OpenTAK, {escape(user.firstName)}!

Your account has been successfully created and verified. You can now start using the OpenTAK Portal.

Your Account Details:
- Username: {escape(user.username)}
- Email: {escape(user.email)}
- Callsign: {escape(user.callsign)}

Getting Started:
1. Login to the portal at {frontend_url}/login
2. Download your TAK certificates from your dashboard
3. Configure your TAK devices with your certificates
4. Join the network and start collaborating!

Need Help?
If you have any questions or need assistance, please contact your onboard coordinator or visit our help center.

Welcome aboard!
The OpenTAK Team"""

            send_html_email(
                subject='Welcome to OpenTAK Portal!',
                recipients=[user.email],
                message=welcome_message,
                title='Welcome to OpenTAK!',
                link_url=f"{frontend_url}/login",
                link_title='Login to Portal'
            )

            current_app.logger.info(f"Welcome email sent to {user.email}")
        except Exception as e:
            current_app.logger.error(f"Failed to send welcome email: {str(e)}")
            # Don't fail verification if email fails

        # Send notification to admins about new completed registration
        try:
            from app.notifications import notify_admin_new_registration
            notify_admin_new_registration(
                username=user.username,
                email=user.email,
                first_name=user.firstName,
                last_name=user.lastName,
                callsign=user.callsign
            )
        except Exception as e:
            current_app.logger.error(f"Failed to send admin notification: {str(e)}")
            # Don't fail verification if notification fails

        # Send email notification to onboard contact
        if onboarding_code.onboardContact:
            try:
                onboard_contact = onboarding_code.onboardContact
                if onboard_contact and onboard_contact.email:
                    notification_message = (
                        f"Using your Onboarding Code '{escape(onboarding_code.name)}' ({escape(onboarding_code.onboardingCode)}), "
                        f"a new registration has been completed:\n\n"
                        f"Username: {escape(user.username)}\n"
                        f"Callsign: {escape(user.callsign)}\n"
                        f"Email: {escape(user.email)}\n\n"
                        f"If this is not who you expect, please contact your administrator."
                    )
                    send_html_email(
                        subject='New User Registration Completed',
                        recipients=[onboard_contact.email],
                        message=notification_message,
                        title='New Registration Completed'
                    )
            except Exception as e:
                current_app.logger.error(f"Failed to send onboard contact notification: {str(e)}")
                # Don't fail verification if email fails

        return jsonify({
            'message': 'Email verified successfully! Your account is now active.',
            'user': {
                'id': user.id,
                'username': user.username,
                'email': user.email,
                'callsign': user.callsign
            }
        }), 200

    except Exception as e:
        current_app.logger.error(f"Email verification failed: {str(e)}")
        return jsonify({'error': f'Email verification failed: {str(e)}'}), 400


@api_v1.route('/auth/change-password', methods=['POST'])
@jwt_required()
def change_password():
    """
    Change password for authenticated user (requires the current password)

    Request body:
    {
        "currentPassword": "string",
        "newPassword": "string"
    }
    """
    try:
        data = request.get_json()
        if not data:
            return jsonify({'error': 'Request body is required'}), 400

        current_password = data.get('currentPassword')
        new_password = data.get('newPassword')

        if not current_password:
            return jsonify({'error': 'Current password is required'}), 400

        if not new_password:
            return jsonify({'error': 'New password is required'}), 400

        password_error = new_password_error(new_password)
        if password_error:
            return jsonify({'error': password_error}), 400

        current_user_id = get_jwt_identity()
        # Convert to int since JWT identity is stored as string
        user = UserModel.get_user_by_id(int(current_user_id))

        if not user:
            return jsonify({'error': 'User not found'}), 404

        if is_service_account(user.username):
            return jsonify({'error': SERVICE_ACCOUNT_PASSWORD_ERROR}), 403

        if user.has_password is False:
            return jsonify({'error': 'No password set; use set password'}), 400

        # Verify the current password against OTS before changing it
        try:
            OTSClient(current_app.config['OTS_URL'], user.username, current_password).login()
        except (AuthenticationError, AuthorizationError):
            current_app.logger.info(f"Change password: incorrect current password for {user.username}")
            return jsonify({'error': 'Current password is incorrect'}), 403
        except ConnectionError as e:
            current_app.logger.error(f"Change password: OTS server unreachable: {str(e)}")
            return jsonify({'error': 'Cannot connect to TAK server. Please try again later.'}), 503
        except Exception as e:
            current_app.logger.error(f"Change password: current password verification failed: {str(e)}")
            return jsonify({'error': 'Could not verify current password'}), 502

        # Change password in OTS
        try:
            ots = OTSClient(current_app.config['OTS_URL'], current_app.config['OTS_USERNAME'], current_app.config['OTS_PASSWORD'])
            ots.reset_user_password(user.username, new_password)
        except Exception as e:
            current_app.logger.error(f"Password reset failed: {str(e)}")
            return jsonify({'error': 'Failed to change password'}), 502

        return jsonify({'message': 'Password changed successfully'}), 200

    except Exception as e:
        current_app.logger.error(f"Change password error: {str(e)}")
        return jsonify({'error': 'Password change failed'}), 400


@api_v1.route('/auth/set-password', methods=['POST'])
@jwt_required()
def set_password():
    """
    Set initial password for OIDC users who don't have one yet.
    Creates the user in OTS if needed, sets the password, and marks has_password=True.

    Request body:
    {
        "newPassword": "string"
    }
    """
    try:
        data = request.get_json()
        if not data:
            return jsonify({'error': 'Request body is required'}), 400

        new_password = data.get('newPassword')
        if not new_password:
            return jsonify({'error': 'Password is required'}), 400

        password_error = new_password_error(new_password)
        if password_error:
            return jsonify({'error': password_error}), 400

        current_user_id = get_jwt_identity()
        user = UserModel.get_user_by_id(int(current_user_id))
        if not user:
            return jsonify({'error': 'User not found'}), 404

        if is_service_account(user.username):
            return jsonify({'error': SERVICE_ACCOUNT_PASSWORD_ERROR}), 403

        # Only for accounts without a password yet (None counts as set); everyone
        # else must go through change-password, which checks the current password.
        if user.has_password is not False:
            return jsonify({'error': 'Password already set; use change password', 'code': 'password_already_set'}), 409

        ots = OTSClient(current_app.config['OTS_URL'], current_app.config['OTS_USERNAME'], current_app.config['OTS_PASSWORD'])

        # Create the OTS account. Never fall back to resetting an existing OTS
        # password: that account may belong to someone else.
        try:
            # A privileged role assigned before the account existed could not reach OTS then
            ots.create_user(user.username, new_password, ['administrator'] if has_privileged_role(user) else ['user'])
            current_app.logger.info(f"Created OTS user {user.username} for OIDC password set")
        except BadRequestError as e:
            try:
                taken = ots.user_exists(user.username)
            except Exception as lookup_error:
                current_app.logger.error(f"Set password: could not look up OTS user {user.username}: {lookup_error}")
                return jsonify({'error': 'Cannot connect to TAK server. Please try again later.'}), 503
            if taken:
                current_app.logger.warning(f"Set password: OTS username {user.username} already exists, not touching it")
                return jsonify({'error': 'This username is already taken on the TAK server. Contact an administrator.',
                                'code': 'username_taken_on_server'}), 409
            current_app.logger.error(f"Failed to create OTS user {user.username}: {e}")
            return jsonify({'error': 'Failed to set password'}), 400
        except ConnectionError as e:
            current_app.logger.error(f"Set password: OTS server unreachable: {e}")
            return jsonify({'error': 'Cannot connect to TAK server. Please try again later.'}), 503
        except Exception as e:
            current_app.logger.error(f"Failed to set password in OTS: {e}")
            return jsonify({'error': 'Failed to set password'}), 502

        # Memberships assigned while the account did not exist yet were only stored locally
        from app.api_v1.users import _group_failure, _ots_group_pairs
        target_groups = _ots_group_pairs({a.group_id: a.direction for a in user.group_associations})
        failed, _ = apply_group_memberships(ots, user.username, set(), target_groups)
        if failed:
            try:
                delete_user_if_present(ots, user.username)
                deleted = True
            except Exception as e:
                current_app.logger.error(f"Set password: could not delete the OTS account '{user.username}' after a "
                                         f"refused group; OTS and the portal now differ: {e}")
                deleted = False
            return _group_failure(failed, not deleted, 'the password was not set', code='ots_groups_refused')

        try:
            user.has_password = True
            db.session.commit()
        except Exception:
            db.session.rollback()
            current_app.logger.exception(f"Set password: could not save has_password for {user.username}")
            body = {'error': 'Failed to set password', 'otsMayDiffer': False}
            try:
                delete_user_if_present(ots, user.username)
            except Exception as e:
                current_app.logger.error(f"Set password: could not delete the OTS account '{user.username}' after the "
                                         f"local save failed; OTS and the portal now differ: {e}")
                body['otsMayDiffer'] = True
            return jsonify(body), 500

        return jsonify({'message': 'Password set successfully'}), 200

    except Exception as e:
        current_app.logger.error(f"Set password error: {str(e)}")
        return jsonify({'error': 'Failed to set password'}), 400


@api_v1.route('/auth/forgot-password', methods=['POST'])
def forgot_password():
    """
    Request a password reset token

    Request body:
    {
        "email": "string"
    }
    """
    try:
        data = request.get_json()
        if not data:
            return jsonify({'error': 'Request body is required'}), 400

        email = data.get('email')
        if not email:
            return jsonify({'error': 'Email is required'}), 400

        # Find user by email
        user = UserModel.query.filter_by(email=email).first()

        # Always return success even if user not found (security best practice)
        if not user:
            current_app.logger.info(f"Password reset requested for non-existent email: {email}")
            return jsonify({'message': 'If an account exists with that email, you will receive reset instructions'}), 200

        # Same answer as for any other address: this public route must not reveal the
        # service account's email. No token is created; the reset route refuses it too.
        if is_service_account(user.username):
            current_app.logger.warning("Password reset requested for the service account; ignored")
            return jsonify({'message': 'If an account exists with that email, you will receive reset instructions'}), 200

        # Delete any existing tokens for this user
        OneTimeTokenModel.query.filter_by(user_id=user.id).delete()

        # Create new reset token
        token = secrets.token_urlsafe(48)
        reset_token = OneTimeTokenModel(
            user_id=user.id,
            token=token,
            token_type='password_reset',
            expires_at=datetime.now() + timedelta(hours=1)
        )

        from app import db
        db.session.add(reset_token)
        db.session.commit()

        # Send reset email
        frontend_url = get_frontend_url()

        reset_url = f"{frontend_url}/reset-password?token={token}"

        reset_message = f"""Hello {escape(user.username)},

We received a request to reset your password. Click the button below to reset it:

{reset_url}

This link will expire in 1 hour.

If you didn't request this password reset, you can safely ignore this email.

Best regards,
OpenTAK Onboarding Portal Team"""

        send_html_email(
            subject='Password Reset Request',
            recipients=[user.email],
            message=reset_message,
            title='Reset Your Password',
            link_url=reset_url,
            link_title='Reset Password'
        )

        current_app.logger.info(f"Password reset email sent to {user.email}")
        return jsonify({'message': 'If an account exists with that email, you will receive reset instructions'}), 200

    except Exception as e:
        current_app.logger.error(f"Forgot password error: {str(e)}")
        return jsonify({'error': 'An error occurred processing your request'}), 500


@api_v1.route('/auth/reset-password', methods=['POST'])
def reset_password():
    """
    Reset password using a token

    Request body:
    {
        "token": "string",
        "new_password": "string"
    }
    """
    try:
        data = request.get_json()
        if not data:
            return jsonify({'error': 'Request body is required'}), 400

        token = data.get('token')
        new_password = data.get('new_password')

        if not token or not new_password:
            return jsonify({'error': 'Token and new password are required'}), 400

        password_error = new_password_error(new_password)
        if password_error:
            return jsonify({'error': password_error}), 400

        # Find and validate token
        reset_token = OneTimeTokenModel.query.filter_by(
            token=token,
            token_type='password_reset',
            is_used=False
        ).first()

        if not reset_token:
            return jsonify({'error': 'Invalid or expired reset token'}), 400

        # Check if token is expired
        if reset_token.expires_at < datetime.now():
            return jsonify({'error': 'Reset token has expired'}), 400

        # Get user
        user = UserModel.query.get(reset_token.user_id)
        if not user:
            return jsonify({'error': 'User not found'}), 404

        if is_service_account(user.username):
            return jsonify({'error': SERVICE_ACCOUNT_PASSWORD_ERROR}), 403

        # Reset password in OTS
        try:
            ots = OTSClient(
                current_app.config['OTS_URL'],
                current_app.config['OTS_USERNAME'],
                current_app.config['OTS_PASSWORD']
            )
            result = ots.reset_user_password(user.username, new_password)
            current_app.logger.info(f"Password reset in OTS: {result}")
        except Exception as e:
            current_app.logger.error(f"OTS password reset failed: {str(e)}")
            return jsonify({'error': 'Failed to reset password in OTS'}), 500

        # Mark token as used
        reset_token.is_used = True
        reset_token.used_at = datetime.now()
        from app import db
        db.session.commit()

        current_app.logger.info(f"Password successfully reset for user: {user.username}")
        return jsonify({'message': 'Password reset successfully'}), 200

    except Exception as e:
        current_app.logger.error(f"Reset password error: {str(e)}")
        return jsonify({'error': 'An error occurred resetting your password'}), 500


@api_v1.route('/auth/permissions', methods=['GET'])
@jwt_required()
def get_user_permissions():
    """
    Get current user's admin permissions (which modules they can access)

    Response:
    {
        "roles": ["string"],
        "modules": ["string"],
        "permissions": ["string"],
        "isAdmin": boolean
    }
    """
    from app.rbac import get_user_roles, get_user_admin_modules, get_user_permissions_list, ADMIN_ROLES

    user_roles = get_user_roles()
    accessible_modules = get_user_admin_modules()

    # Check if user has any admin role
    is_admin = any(role in ADMIN_ROLES for role in user_roles)

    # Personal event leaders (normal sessions only): the teams whose leader page they may open
    claims = get_jwt()
    designations = []
    if claims.get('event_leader_team') is None and not claims.get('kiosk_session'):
        from app.api_v1.events import leader_designations_for
        designations = leader_designations_for(get_jwt_identity())

    return jsonify({
        'roles': user_roles,
        'modules': accessible_modules,
        'permissions': get_user_permissions_list(),
        'isAdmin': is_admin,
        'leaderDesignations': designations
    }), 200


def _remove_unsaved_ots_user(ots, username, local_user=None):
    """Roll back and delete an OTS account this request created but could not save locally.

    local_user is the row UserModel.create_user already committed for it: it goes first, and
    if that fails the OTS account is kept so the two stay together.
    """
    from app.models import db
    db.session.rollback()
    if local_user is not None:
        try:
            db.session.delete(local_user)
            db.session.commit()
        except Exception:
            db.session.rollback()
            current_app.logger.exception(
                f"Email-link approval: could not remove the new local user {username}; keeping its OTS account")
            return
    try:
        delete_user_if_present(ots, username)
    except Exception:
        current_app.logger.exception(
            f"Email-link approval: could not delete OTS user {username}; OTS and the portal now differ")


@api_v1.route('/registration/approve/<token>', methods=['GET'])
def approve_registration(token):
    """
    Approve a pending registration via email link
    Changes status to pending_verification and sends email verification link to user
    """
    from app.models import db

    # Find pending registration by approval token
    pending = PendingRegistrationModel.query.filter_by(approval_token=token).first()

    if not pending:
        return f"""
        <html>
        <head><title>Registration Approval</title></head>
        <body style="font-family: Arial, sans-serif; max-width: 600px; margin: 50px auto; text-align: center;">
            <h1 style="color: #dc3545;">Invalid or Expired Link</h1>
            <p>This approval link is invalid or has already been used.</p>
        </body>
        </html>
        """, 400

    # Check if expired
    if pending.expires_at < datetime.now():
        PendingRegistrationModel.delete_by_id(pending.id)
        return f"""
        <html>
        <head><title>Registration Approval</title></head>
        <body style="font-family: Arial, sans-serif; max-width: 600px; margin: 50px auto; text-align: center;">
            <h1 style="color: #dc3545;">Link Expired</h1>
            <p>This approval link has expired. The registration request has been deleted.</p>
        </body>
        </html>
        """, 400

    # Check if already processed
    if pending.approval_status not in ['pending_approval']:
        return f"""
        <html>
        <head><title>Registration Approval</title></head>
        <body style="font-family: Arial, sans-serif; max-width: 600px; margin: 50px auto; text-align: center;">
            <h1 style="color: #ffc107;">Already Processed</h1>
            <p>This registration has already been {escape(pending.approval_status)}.</p>
        </body>
        </html>
        """, 400

    ots_user_created = False  # this request created the OTS account and nothing local owns it yet
    new_user = None
    try:
        # Double-check for duplicates
        if UserModel.get_user_by_username(pending.username):
            PendingRegistrationModel.delete_by_id(pending.id)
            return f"""
            <html>
            <head><title>Registration Approval</title></head>
            <body style="font-family: Arial, sans-serif; max-width: 600px; margin: 50px auto; text-align: center;">
                <h1 style="color: #dc3545;">Username Already Exists</h1>
                <p>A user with this username already exists.</p>
            </body>
            </html>
            """, 409

        if UserModel.query.filter_by(email=pending.email).first():
            PendingRegistrationModel.delete_by_id(pending.id)
            return f"""
            <html>
            <head><title>Registration Approval</title></head>
            <body style="font-family: Arial, sans-serif; max-width: 600px; margin: 50px auto; text-align: center;">
                <h1 style="color: #dc3545;">Email Already Registered</h1>
                <p>A user with this email already exists.</p>
            </body>
            </html>
            """, 409

        # Get onboarding code
        onboarding_code = OnboardingCodeModel.get_onboarding_code_by_id(pending.onboarding_code_id)
        if not onboarding_code:
            return f"""
            <html>
            <head><title>Registration Approval</title></head>
            <body style="font-family: Arial, sans-serif; max-width: 600px; margin: 50px auto; text-align: center;">
                <h1 style="color: #dc3545;">Error</h1>
                <p>Onboarding code no longer valid.</p>
            </body>
            </html>
            """, 400

        # This link may have been mailed to non-administrators
        if code_hands_out_permissions(onboarding_code) and not token.startswith(ADMIN_ONLY_APPROVAL_TOKEN_PREFIX):
            current_app.logger.warning(f"Refused approval link for {pending.username}: not issued to administrators only")
            account_kind = 'an administrator account' if has_privileged_role(onboarding_code) else 'an account with management permissions'
            return f"""
            <html>
            <head><title>Registration Approval</title></head>
            <body style="font-family: Arial, sans-serif; max-width: 600px; margin: 50px auto; text-align: center;">
                <h1 style="color: #dc3545;">Approval In The Portal Required</h1>
                <p>This registration would create {account_kind}. It must be approved in the portal by someone who holds those permissions.</p>
            </body>
            </html>
            """, 403

        # Create user in OTS
        ots = OTSClient(current_app.config['OTS_URL'], current_app.config['OTS_USERNAME'], current_app.config['OTS_PASSWORD'])

        ots_roles = ['user']
        if onboarding_code.roles:
            if has_privileged_role(onboarding_code):
                ots_roles = ['administrator']

        ots.create_user(
            username=pending.username,
            password=pending.password,
            roles=ots_roles
        )
        ots_user_created = True
        current_app.logger.info(f"Email-link approval: created OTS user {pending.username}")

        # Create local user
        expiry_date = onboarding_code.userExpiryDate if onboarding_code.userExpiryDate else None

        new_user = UserModel.create_user(
            username=pending.username,
            email=pending.email,
            firstname=pending.firstName,
            lastname=pending.lastName,
            callsign=pending.callsign,
            expirydate=expiry_date,
            onboardedby=onboarding_code.onboardContactId
        )

        if isinstance(new_user, dict) and 'error' in new_user:
            _remove_unsaved_ots_user(ots, pending.username)
            return f"""
            <html>
            <head><title>Registration Approval</title></head>
            <body style="font-family: Arial, sans-serif; max-width: 600px; margin: 50px auto; text-align: center;">
                <h1 style="color: #dc3545;">Error</h1>
                <p>Failed to create user in local database.</p>
            </body>
            </html>
            """, 500

        new_user.emailVerified = True

        # Initial profile language captured at registration
        if pending.language:
            new_user.language = pending.language

        for role in onboarding_code.roles:
            new_user.roles.append(role)

        failed_groups = assign_ots_groups(pending.username, onboarding_code, new_user)
        from app.api_v1.events import record_event_registration
        record_event_registration(pending.username, onboarding_code)

        onboarding_code.uses += 1

        pending.approval_status = 'approved'
        pending.approved_at = datetime.now()

        db.session.commit()
        ots_user_created = False
        from app.api_v1.events import apply_registration_memberships
        apply_registration_memberships(pending.username)

        PendingRegistrationModel.delete_by_id(pending.id)

        # Send welcome email
        frontend_url = get_frontend_url()
        try:
            welcome_message = f"""Hello {escape(new_user.firstName)},

Great news! Your registration request for OpenTAK Portal has been approved!

Your account is now active and you can log in immediately.

Your Account Details:
- Username: {escape(new_user.username)}
- Email: {escape(new_user.email)}
- Callsign: {escape(new_user.callsign)}

Getting Started:
1. Login to the portal at {frontend_url}/login
2. Download your TAK certificates from your dashboard
3. Configure your TAK devices with your certificates
4. Join the network and start collaborating!

Welcome to the team!
The OpenTAK Team"""

            send_html_email(
                subject='Welcome to OpenTAK Portal - Registration Approved!',
                recipients=[new_user.email],
                message=welcome_message,
                title='Welcome to OpenTAK!',
                link_url=f"{frontend_url}/login",
                link_title='Login to Portal'
            )
        except Exception as e:
            current_app.logger.error(f"Failed to send welcome email: {str(e)}")

        current_app.logger.info(f"Email-link approval: user {pending.username} created and approved")

        groups_warning = ''
        if failed_groups:
            groups_warning = (
                '<p style="color: #856404; background: #fff3cd; padding: 10px; border-radius: 4px;">'
                'OpenTAK Server refused these groups, so the user is not in them: '
                f'<strong>{escape(", ".join(failed_groups))}</strong>. Add them in the portal.</p>'
            )

        return f"""
        <html>
        <head><title>Registration Approved</title></head>
        <body style="font-family: Arial, sans-serif; max-width: 600px; margin: 50px auto; text-align: center;">
            <h1 style="color: #28a745;">Registration Approved!</h1>
            <p>The registration for <strong>{escape(new_user.username)}</strong> has been approved.</p>
            <p>Their account is now active and they can log in immediately.</p>
            <p>A welcome email has been sent to <strong>{escape(new_user.email)}</strong>.</p>
            {groups_warning}
            <div style="margin-top: 30px;">
                <p style="color: #666;">Registration Details:</p>
                <ul style="list-style: none; padding: 0;">
                    <li>Username: {escape(new_user.username)}</li>
                    <li>Email: {escape(new_user.email)}</li>
                    <li>Callsign: {escape(new_user.callsign)}</li>
                </ul>
            </div>
        </body>
        </html>
        """, 200

    except Exception:
        current_app.logger.exception(f"Registration approval failed for {pending.username}")
        if ots_user_created:
            _remove_unsaved_ots_user(ots, pending.username, new_user if isinstance(new_user, UserModel) else None)
        return f"""
        <html>
        <head><title>Registration Approval</title></head>
        <body style="font-family: Arial, sans-serif; max-width: 600px; margin: 50px auto; text-align: center;">
            <h1 style="color: #dc3545;">Error</h1>
            <p>An error occurred while approving the registration.</p>
        </body>
        </html>
        """, 500


@api_v1.route('/registration/reject/<token>', methods=['GET'])
def reject_registration(token):
    """
    Reject a pending registration via email link
    Deletes the pending registration and notifies the user
    """
    from app.models import db

    # Find pending registration by approval token
    pending = PendingRegistrationModel.query.filter_by(approval_token=token).first()

    if not pending:
        return f"""
        <html>
        <head><title>Registration Rejection</title></head>
        <body style="font-family: Arial, sans-serif; max-width: 600px; margin: 50px auto; text-align: center;">
            <h1 style="color: #dc3545;">Invalid or Expired Link</h1>
            <p>This rejection link is invalid or has already been used.</p>
        </body>
        </html>
        """, 400

    # Check if already processed
    if pending.approval_status not in ['pending_approval']:
        return f"""
        <html>
        <head><title>Registration Rejection</title></head>
        <body style="font-family: Arial, sans-serif; max-width: 600px; margin: 50px auto; text-align: center;">
            <h1 style="color: #ffc107;">Already Processed</h1>
            <p>This registration has already been {escape(pending.approval_status)}.</p>
        </body>
        </html>
        """, 400

    username = pending.username
    email = pending.email
    first_name = pending.firstName

    try:
        # Send rejection email to user
        try:
            rejection_message = f"""Hello {escape(first_name)},

We regret to inform you that your registration request for OpenTAK Portal has been declined.

If you believe this was in error or have any questions, please contact your administrator.

Thank you for your interest in OpenTAK.

Best regards,
The OpenTAK Team"""

            send_html_email(
                subject='Registration Request Declined - OpenTAK Portal',
                recipients=[email],
                message=rejection_message,
                title='Registration Declined'
            )
        except Exception as e:
            current_app.logger.error(f"Failed to send rejection email: {str(e)}")

        # Delete the pending registration
        PendingRegistrationModel.delete_by_id(pending.id)

        current_app.logger.info(f"Registration rejected for {username}")

        return f"""
        <html>
        <head><title>Registration Rejected</title></head>
        <body style="font-family: Arial, sans-serif; max-width: 600px; margin: 50px auto; text-align: center;">
            <h1 style="color: #dc3545;">Registration Rejected</h1>
            <p>The registration for <strong>{escape(username)}</strong> has been rejected.</p>
            <p>The user has been notified by email.</p>
        </body>
        </html>
        """, 200

    except Exception:
        current_app.logger.exception(f"Registration rejection failed for {username}")
        return f"""
        <html>
        <head><title>Registration Rejection</title></head>
        <body style="font-family: Arial, sans-serif; max-width: 600px; margin: 50px auto; text-align: center;">
            <h1 style="color: #dc3545;">Error</h1>
            <p>An error occurred while rejecting the registration.</p>
        </body>
        </html>
        """, 500
