"""
OTS Groups API endpoints
CRUD operations for OTS group management, syncing, and member management
"""

from flask import request, jsonify, current_app
from flask_jwt_extended import jwt_required
from app.api_v1 import api_v1
from app.rbac import has_permission, require_permission
from app.models import EventTeamModel, OTSGroupModel, UserModel, db
from app.api_v1.users import OTS_MAY_DIFFER_ERROR, _group_failure
from app.ots import apply_group_memberships, match_ots_username
from app.pagination import search_and_paginate
import datetime


def _ots_status_code(exc):
    """HTTP status of a failed OTSClient call (request_handler raises with the response dict as arg)."""
    if exc.args and isinstance(exc.args[0], dict):
        return exc.args[0].get('status_code')
    return None


def _ots_group_members(client, group_name):
    """The member list OTS returns for a group (a plain list in OTS 1.7/1.8); raises if OTS fails."""
    ots_data = client.get_group_members(group_name).get('response', {})
    if isinstance(ots_data, dict):
        return ots_data.get('results', ots_data.get('members', []))
    if isinstance(ots_data, list):
        return ots_data
    return []


def _ots_directions(client, group_name, username):
    """(name OTS knows username by, its directions in the group) according to OTS.

    OTS looks members up by exact name, so the name is resolved like find_ots_account does;
    a user OTS does not list keeps the requested name and has no directions.
    Raises BadRequestError if several members differ from username only in case.
    """
    members = [m for m in _ots_group_members(client, group_name) if isinstance(m, dict)]
    ots_name = match_ots_username([m.get('username') for m in members], username)
    if ots_name is None:
        return username, set()
    return ots_name, {(m.get('direction') or '').upper() for m in members
                      if m.get('username') == ots_name} & {'IN', 'OUT'}


def _direction_of(dirs):
    """The local direction value for a set of OTS directions, None for no membership."""
    return 'BOTH' if dirs == {'IN', 'OUT'} else next(iter(dirs), None)


def _set_local_direction(group, user, dirs):
    """Make the local membership row match dirs: update, create, or delete it."""
    from app.models import GroupUserAssociation
    existing = GroupUserAssociation.query.filter_by(group_id=group.id, user_id=user.id).first()
    direction = _direction_of(dirs)
    if direction is None:
        if existing:
            db.session.delete(existing)
    elif existing:
        existing.direction = direction
    else:
        db.session.add(GroupUserAssociation(group_id=group.id, user_id=user.id, direction=direction))
    db.session.commit()


def _save_local_direction(client, group, user, ots_name, old_dirs, new_dirs, local_dirs=None):
    """Save the local membership (local_dirs, default new_dirs) after OTS moved ots_name from
    old_dirs to new_dirs. Pending changes in the session (event grants) are committed with it.

    Returns None, or a 500 response after putting OTS back to old_dirs when the save failed.
    """
    try:
        _set_local_direction(group, user, new_dirs if local_dirs is None else local_dirs)
        return None
    except Exception:
        db.session.rollback()
        current_app.logger.exception(f"Could not save the membership of {ots_name} in group '{group.name}', reverting OTS")
    # A failed revert puts OTS back to new_dirs itself, so OTS then differs from the portal
    failed, _ = apply_group_memberships(
        client, ots_name, {(group.name, d) for d in new_dirs}, {(group.name, d) for d in old_dirs})
    if failed:
        return jsonify({'error': 'Could not save the change in the portal. ' + OTS_MAY_DIFFER_ERROR,
                        'otsMayDiffer': True}), 500
    return jsonify({'error': 'Could not save the change in the portal; nothing was changed',
                    'otsMayDiffer': False}), 500


def _event_teams_of(group):
    return [{'id': t.id, 'name': t.name} for t in EventTeamModel.query.filter_by(otsGroupId=group.id).all()]


def _missing_fields(group):
    return {
        'missingInOts': group.missing_in_ots,
        'missingSince': group.ots_missing_since.isoformat() if group.ots_missing_since else None,
    }


@api_v1.route('/groups', methods=['GET'])
@jwt_required()
@require_permission('groups.view')
def get_groups():
    """Get OTS groups, optionally filtered by search and paginated (all groups when per_page is omitted)"""
    groups, meta = search_and_paginate(
        OTSGroupModel.query, OTSGroupModel.name,
        [OTSGroupModel.name, OTSGroupModel.display_name, OTSGroupModel.description])

    return jsonify({
        'groups': [{
            'id': g.id,
            'name': g.name,
            'displayName': g.display_name,
            'description': g.description,
            'active': g.active,
            'syncedAt': g.synced_at.isoformat() if g.synced_at else None,
            **_missing_fields(g),
            'userCount': len(g.users),
            'onboardingCodeCount': len(g.onboarding_codes)
        } for g in groups],
        **meta
    }), 200


@api_v1.route('/groups/<int:group_id>', methods=['GET'])
@jwt_required()
@require_permission('groups.view')
def get_group(group_id):
    """Get group by ID with details including members"""
    group = OTSGroupModel.get_by_id(group_id)
    if not group:
        return jsonify({'error': 'Group not found'}), 404

    return jsonify({
        'id': group.id,
        'name': group.name,
        'displayName': group.display_name,
        'description': group.description,
        'active': group.active,
        'syncedAt': group.synced_at.isoformat() if group.synced_at else None,
        **_missing_fields(group),
        **({'users': [{'id': u.id, 'username': u.username, 'callsign': u.callsign, 'email': u.email} for u in group.users]}
           if has_permission('groups.members.view') else {}),
        'onboardingCodes': [{'id': c.id, 'name': c.name} for c in group.onboarding_codes],
        'eventTeams': _event_teams_of(group)
    }), 200


@api_v1.route('/groups', methods=['POST'])
@jwt_required()
@require_permission('groups.edit')
def create_group():
    """Create a new OTS group (locally and in OTS)"""
    data = request.get_json()

    if not data.get('name'):
        return jsonify({'error': 'Name is required'}), 400

    # OTS stores bleach.clean(name), so names with these characters would not match the portal's copy
    if not isinstance(data['name'], str) or any(c in data['name'] for c in '<>&"\''):
        return jsonify({'error': 'Group name contains characters that OpenTAK Server does not accept (< > & " \')'}), 400

    from app.api_v1.events import EVENT_GROUP_RE
    if EVENT_GROUP_RE.match(data['name']):
        return jsonify({'error': 'This group name is reserved for groups managed by the Events module'}), 400

    existing = OTSGroupModel.get_by_name(data['name'])
    if existing and not existing.missing_in_ots:
        return jsonify({'error': 'Group already exists'}), 409

    try:
        # Create in OTS first
        from app.ots import otsClient
        try:
            otsClient.create_group(
                name=data['name'],
                description=data.get('description', '')
            )
            current_app.logger.info(f"Created group '{data['name']}' in OTS")
        except Exception as e:
            current_app.logger.error(f"Failed to create group '{data['name']}' in OTS: {str(e)}")
            return jsonify({'error': f'Failed to create group in OTS: {str(e)}'}), 400

        if existing:
            # Restore path: the group was removed in OTS, it now exists there again
            existing.ots_missing_since = None
            existing.synced_at = datetime.datetime.utcnow()
            db.session.commit()
            return jsonify({
                'message': 'Group restored in OpenTAK Server',
                'group': {
                    'id': existing.id,
                    'name': existing.name,
                    'displayName': existing.display_name
                }
            }), 200

        # Create locally
        group = OTSGroupModel.create_group(
            name=data['name'],
            display_name=data.get('displayName'),
            description=data.get('description', ''),
            active=data.get('active', True)
        )

        if isinstance(group, dict) and 'error' in group:
            return jsonify(group), 400

        group.synced_at = datetime.datetime.utcnow()
        db.session.commit()

        return jsonify({
            'message': 'Group created successfully',
            'group': {
                'id': group.id,
                'name': group.name,
                'displayName': group.display_name
            }
        }), 201

    except Exception as e:
        return jsonify({'error': f'Failed to create group: {str(e)}'}), 400


@api_v1.route('/groups/<int:group_id>', methods=['PUT'])
@jwt_required()
@require_permission('groups.edit')
def update_group(group_id):
    """Update group local metadata"""
    group = OTSGroupModel.get_by_id(group_id)
    if not group:
        return jsonify({'error': 'Group not found'}), 404

    data = request.get_json()

    try:
        if 'displayName' in data:
            group.display_name = data['displayName']
        if 'description' in data:
            group.description = data['description']
        if 'active' in data:
            group.active = data['active']

        db.session.commit()

        return jsonify({
            'message': 'Group updated successfully',
            'group': {
                'id': group.id,
                'name': group.name,
                'displayName': group.display_name,
                'description': group.description,
                'active': group.active
            }
        }), 200

    except Exception as e:
        db.session.rollback()
        return jsonify({'error': f'Failed to update group: {str(e)}'}), 400


@api_v1.route('/groups/<int:group_id>', methods=['DELETE'])
@jwt_required()
@require_permission('groups.delete')
def delete_group(group_id):
    """Remove a group: from OTS first (unless it is already flagged as gone there), then locally"""
    group = OTSGroupModel.get_by_id(group_id)
    if not group:
        return jsonify({'error': 'Group not found'}), 404

    affected = {
        'memberCount': len(group.users),
        'onboardingCodes': [{'id': c.id, 'name': c.name} for c in group.onboarding_codes],
        'eventTeams': _event_teams_of(group),
    }
    removed_from_ots = False

    if not group.missing_in_ots:
        from app.ots import otsClient
        try:
            otsClient.delete_group(group.name)
            removed_from_ots = True
            current_app.logger.info(f"Deleted group '{group.name}' from OTS")
        except Exception as e:
            if _ots_status_code(e) == 404:
                current_app.logger.info(f"Group '{group.name}' already gone from OTS, removing locally")
            else:
                current_app.logger.error(f"Failed to delete group '{group.name}' from OTS: {str(e)}")
                return jsonify({'error': f'Failed to delete group in OTS: {str(e)}'}), 502

    try:
        name = group.name
        OTSGroupModel.remove_local(group)
        db.session.commit()
        current_app.logger.info(f"Removed group '{name}' from the portal")
        return jsonify({
            'message': 'Group removed',
            'removedFromOts': removed_from_ots,
            'affected': affected
        }), 200
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': f'Failed to delete group: {str(e)}'}), 400


@api_v1.route('/groups/<int:group_id>/members', methods=['GET'])
@jwt_required()
@require_permission('groups.members.view')
def get_group_members(group_id):
    """Get members of a group from OTS with direction info"""
    group = OTSGroupModel.get_by_id(group_id)
    if not group:
        return jsonify({'error': 'Group not found'}), 404

    # Fetch members from OTS (includes direction and active status)
    ots_members = []
    try:
        from app.ots import otsClient
        ots_members = _ots_group_members(otsClient, group.name)
    except Exception as e:
        current_app.logger.warning(f"Failed to fetch OTS members for group '{group.name}': {str(e)}")

    # Enrich OTS members with local user info where possible
    members = []
    for m in ots_members:
        username = m.get('username', '') if isinstance(m, dict) else str(m)
        direction = m.get('direction', '') if isinstance(m, dict) else ''
        active = m.get('active', True) if isinstance(m, dict) else True

        local_user = UserModel.get_user_by_username(username) if username else None
        members.append({
            'username': username,
            'direction': direction,
            'active': active,
            'localUserId': local_user.id if local_user else None,
            'callsign': local_user.callsign if local_user else None,
        })

    return jsonify({
        'members': members,
    }), 200


@api_v1.route('/groups/<int:group_id>/members', methods=['POST'])
@jwt_required()
@require_permission('groups.members.edit')
def add_group_member(group_id):
    """Add a user to a group in OTS with a specific direction"""
    group = OTSGroupModel.get_by_id(group_id)
    if not group:
        return jsonify({'error': 'Group not found'}), 404

    if group.missing_in_ots:
        return jsonify({'error': f"Group '{group.name}' was not found in OpenTAK Server"}), 409

    data = request.get_json()
    username = data.get('username')
    user_id = data.get('userId')
    direction = data.get('direction', 'BOTH')

    if direction not in ('IN', 'OUT', 'BOTH'):
        return jsonify({'error': 'Direction must be IN, OUT, or BOTH'}), 400

    # Resolve user
    user = None
    if user_id:
        user = UserModel.get_user_by_id(user_id)
        if not user:
            return jsonify({'error': 'User not found'}), 404
        username = user.username
    elif username:
        user = UserModel.get_user_by_username(username.lower())
    else:
        return jsonify({'error': 'username or userId is required'}), 400

    try:
        from app.ots import otsClient

        new_dirs = set(['IN', 'OUT'] if direction == 'BOTH' else [direction])

        # OTS, not the local row, says which directions the user has now and so what to remove or revert
        try:
            ots_name, old_dirs = _ots_directions(otsClient, group.name, username)
        except Exception as e:
            current_app.logger.error(f"Could not read the members of OTS group '{group.name}': {e}")
            return _group_failure([group.name], False, 'nothing was changed')

        # Sides an event grant wants stay in OTS until the event ends; locally only what was asked
        ots_dirs = new_dirs
        if user:
            from app.api_v1.events import event_wanted_sides, hand_dropped_sides_to_events
            ots_dirs = new_dirs | (old_dirs & event_wanted_sides(user.id).get(group.name, set()))

        # Add the new directions and remove the ones no longer wanted, all or nothing
        failed, unreverted = apply_group_memberships(
            otsClient, ots_name, {(group.name, d) for d in old_dirs}, {(group.name, d) for d in ots_dirs})
        if failed:
            db.session.rollback()
            return _group_failure(failed, bool(unreverted), 'nothing was changed')

        # Track locally
        if user:
            hand_dropped_sides_to_events(user.id, {(group.name, d) for d in old_dirs - new_dirs})
            error = _save_local_direction(otsClient, group, user, ots_name, old_dirs, ots_dirs, new_dirs)
            if error:
                return error

        current_app.logger.info(f"Set user {username} in group '{group.name}' direction={direction}")

        return jsonify({
            'message': f'Added {username} to group {group.name} ({direction})',
            # Sides the change would have removed but an event still needs (removed when it ends)
            'keptForEvent': sorted((old_dirs - new_dirs) & ots_dirs),
        }), 200

    except Exception:
        db.session.rollback()
        current_app.logger.exception(f"Failed to add {username} to group '{group.name}'")
        return jsonify({'error': 'Failed to add member'}), 500


@api_v1.route('/groups/<int:group_id>/members/<path:username>', methods=['DELETE'])
@jwt_required()
@require_permission('groups.members.edit')
def remove_group_member(group_id, username):
    """Remove a user from a group in OTS for a specific direction"""
    group = OTSGroupModel.get_by_id(group_id)
    if not group:
        return jsonify({'error': 'Group not found'}), 404

    direction = request.args.get('direction', 'BOTH')
    if direction not in ('IN', 'OUT', 'BOTH'):
        return jsonify({'error': 'Direction must be IN, OUT, or BOTH'}), 400

    try:
        from app.ots import otsClient
        removed = {'IN', 'OUT'} if direction == 'BOTH' else {direction}

        user = UserModel.get_user_by_username(username.lower())
        # OTS, not the local row, says which directions the user has now and so what to remove or revert
        try:
            ots_name, ots_dirs = _ots_directions(otsClient, group.name, username)
        except Exception as e:
            current_app.logger.error(f"Could not read the members of OTS group '{group.name}': {e}")
            return _group_failure([group.name], False, 'nothing was changed')
        target = local_target = ots_dirs - removed
        if user:
            # Sides only an event added are not the user's to keep locally; sides an event
            # grant wants stay in OTS until the event ends
            from app.api_v1.events import (event_only_sides, event_wanted_sides, hand_dropped_sides_to_events,
                                           local_group_sides)
            local_target = target - event_only_sides(user.id, local_group_sides(user.id)).get(group.name, set())
            target = local_target | (ots_dirs & event_wanted_sides(user.id).get(group.name, set()))
        failed, unreverted = apply_group_memberships(otsClient, ots_name, {(group.name, d) for d in ots_dirs},
                                                     {(group.name, d) for d in target})
        if failed:
            db.session.rollback()
            return _group_failure(failed, bool(unreverted), 'nothing was changed')

        # Update local tracking
        if user:
            hand_dropped_sides_to_events(user.id, {(group.name, d) for d in ots_dirs & removed})
            error = _save_local_direction(otsClient, group, user, ots_name, ots_dirs, target, local_target)
            if error:
                return error

        current_app.logger.info(f"Removed user {username} from group '{group.name}' direction={direction}")

        return jsonify({
            'message': f'Removed {username} from group {group.name} ({direction})',
            # Sides the change would have removed but an event still needs (removed when it ends)
            'keptForEvent': sorted(ots_dirs & removed & target),
        }), 200

    except Exception:
        db.session.rollback()
        current_app.logger.exception(f"Failed to remove {username} from group '{group.name}'")
        return jsonify({'error': 'Failed to remove member'}), 500


@api_v1.route('/groups/sync', methods=['POST'])
@jwt_required()
@require_permission('groups.sync')
def sync_groups_from_ots():
    """Sync groups from OTS server to local database"""
    try:
        from app.ots import otsClient
        from app.api_v1.events import EVENT_GROUP_RE

        current_app.logger.info("Starting OTS group sync")
        ots_response = otsClient.get_all_pages(otsClient.get_groups, sort_by='id')

        body = ots_response.get('response', {})
        ots_groups = []
        skip_reason = None
        results = body.get('results') if isinstance(body, dict) else None
        total = body.get('total') if isinstance(body, dict) else None
        if isinstance(results, list):
            # Upserts only use well-formed entries; the missing-check below needs a fully valid list
            ots_groups = [g for g in results if isinstance(g, dict) and isinstance(g.get('name'), str) and g['name']]
        if not isinstance(results, list) or not all(isinstance(g, dict) for g in results):
            skip_reason = 'malformed'
        elif not isinstance(total, int) or isinstance(total, bool):
            skip_reason = 'malformed'
        elif not results:
            skip_reason = 'empty'
        elif len(results) != total:
            skip_reason = 'incomplete'
        else:
            names = [g.get('name') for g in results]
            if not all(isinstance(n, str) and n for n in names):
                skip_reason = 'invalid'
            elif len(set(names)) != total:
                skip_reason = 'invalid'

        synced = 0
        created = 0
        updated = 0
        seen_names = set()

        for ots_group in ots_groups:
            group_name = ots_group['name']
            description = ots_group.get('description', '')
            if EVENT_GROUP_RE.match(group_name):
                continue  # portal-managed per-event groups (e.g. evt3_parked) stay out of the portal
            seen_names.add(group_name)

            existing = OTSGroupModel.get_by_name(group_name)
            if existing:
                if description:
                    existing.description = description
                existing.synced_at = datetime.datetime.utcnow()
                updated += 1
            else:
                group = OTSGroupModel(
                    name=group_name,
                    display_name=group_name.replace('_', ' ').title(),
                    description=description,
                    synced_at=datetime.datetime.utcnow()
                )
                db.session.add(group)
                created += 1

            synced += 1

        marked_missing = []
        restored = []
        if skip_reason:
            current_app.logger.warning(f"OTS group sync: missing-group check skipped: {skip_reason}")
        else:
            now = datetime.datetime.utcnow()
            for local in OTSGroupModel.get_all():
                if EVENT_GROUP_RE.match(local.name):
                    continue
                if local.name in seen_names:
                    if local.missing_in_ots:
                        local.ots_missing_since = None
                        restored.append(local.name)
                elif not local.missing_in_ots:
                    local.ots_missing_since = now
                    marked_missing.append(local.name)

        db.session.commit()

        missing_total = OTSGroupModel.query.filter(OTSGroupModel.ots_missing_since.isnot(None)).count()
        current_app.logger.info(
            f"OTS group sync complete: {synced} synced, {created} created, {updated} updated, "
            f"{len(marked_missing)} marked missing, {len(restored)} restored")

        return jsonify({
            'message': f'Synced {synced} groups from OTS ({created} new, {updated} updated)',
            'synced': synced,
            'created': created,
            'updated': updated,
            'markedMissing': len(marked_missing),
            'markedMissingGroups': marked_missing,
            'restored': len(restored),
            'restoredGroups': restored,
            'missingTotal': missing_total,
            'missingCheckSkipped': skip_reason
        }), 200

    except ConnectionError as e:
        current_app.logger.error(f"OTS group sync failed - connection error: {str(e)}")
        return jsonify({'error': 'Cannot connect to OTS server'}), 503
    except Exception as e:
        current_app.logger.error(f"OTS group sync failed: {str(e)}")
        db.session.rollback()
        return jsonify({'error': f'Failed to sync groups: {str(e)}'}), 400
