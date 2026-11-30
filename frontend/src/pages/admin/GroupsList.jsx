import { useState, useMemo, useEffect } from 'react';
import { useQuery, useMutation, useQueryClient, keepPreviousData } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { groupsAPI, usersAPI } from '../../services/api';
import { formatDateTime, useDateFormat } from '../../utils/formatDate';
import { useNotification } from '../../contexts/NotificationContext';
import { useAuth } from '../../contexts/AuthContext';
import Pagination from '../../components/Pagination';
import { moduleLabel } from '../../utils/permissions';
import '../../components/AdminTable.css';

function GroupsList() {
  const { t } = useTranslation();
  const dateFormat = useDateFormat();
  const queryClient = useQueryClient();
  const { showError, showWarning, confirm } = useNotification();
  const { can } = useAuth();
  const canEdit = can('groups.edit');
  const canDelete = can('groups.delete');
  const canSync = can('groups.sync');
  const canViewMembers = can('groups.members.view');
  const canEditMembers = can('groups.members.edit');
  // Adding members picks from the user list, which needs view access to users
  const canPickUsers = canEditMembers && can('users.accounts.view');
  const [showModal, setShowModal] = useState(false);
  const [editing, setEditing] = useState(null);
  const [memberSearch, setMemberSearch] = useState('');
  const [formData, setFormData] = useState({
    name: '',
    displayName: '',
    description: '',
    active: true
  });
  const [error, setError] = useState('');
  const [page, setPage] = useState(1);
  const [perPage, setPerPage] = useState(20);
  const [search, setSearch] = useState('');
  const [debouncedSearch, setDebouncedSearch] = useState('');

  // Debounce search input
  useEffect(() => {
    const timer = setTimeout(() => {
      setDebouncedSearch(search);
      setPage(1); // Reset to page 1 when search changes
    }, 500); // Wait 500ms after user stops typing

    return () => clearTimeout(timer);
  }, [search]);

  const { data: groupsData, isLoading } = useQuery({
    queryKey: ['groups', page, perPage, debouncedSearch],
    queryFn: async () => {
      // perPage 0 = all: omit paging so the API returns every group
      const params = perPage ? { page, per_page: perPage, search: debouncedSearch } : { search: debouncedSearch };
      const response = await groupsAPI.getAll(params);
      return response.data;
    },
    // Keep showing the current rows while the next page/search loads, so the search box keeps focus
    placeholderData: keepPreviousData,
  });

  const { data: membersData, isLoading: membersLoading } = useQuery({
    queryKey: ['group-members', editing?.id],
    queryFn: async () => {
      const response = await groupsAPI.getMembers(editing.id);
      return response.data;
    },
    enabled: !!editing?.id && canViewMembers,
  });

  const { data: usersData } = useQuery({
    queryKey: ['users'],
    queryFn: async () => {
      const response = await usersAPI.getAll({ per_page: 1000 });
      return response.data;
    },
    enabled: showModal && canPickUsers,
  });

  const createMutation = useMutation({
    mutationFn: (data) => groupsAPI.create(data),
    onSuccess: () => {
      queryClient.invalidateQueries(['groups']);
      closeModal();
    },
    onError: (err) => setError(err.response?.data?.error || t('admin.groups.failedCreate')),
  });

  const updateMutation = useMutation({
    mutationFn: ({ id, data }) => groupsAPI.update(id, data),
    onSuccess: () => {
      queryClient.invalidateQueries(['groups']);
      closeModal();
    },
    onError: (err) => setError(err.response?.data?.error || t('admin.groups.failedUpdate')),
  });

  // Groups can be flagged/removed, which changes what users and onboarding codes show
  const invalidateGroupDependents = () => {
    queryClient.invalidateQueries(['groups']);
    queryClient.invalidateQueries(['users']);
    queryClient.invalidateQueries(['onboardingCodes']);
  };

  const deleteMutation = useMutation({
    mutationFn: (id) => groupsAPI.delete(id),
    onSuccess: () => invalidateGroupDependents(),
    onError: (err) => showError(err.response?.data?.error || t('admin.groups.failedDelete')),
  });

  const syncMutation = useMutation({
    mutationFn: () => groupsAPI.syncFromOts(),
    onSuccess: () => {
      invalidateGroupDependents();
      setError('');
    },
    onError: (err) => showError(err.response?.data?.error || t('admin.groups.failedSync')),
  });

  // Sides an event still needs stay in OTS until the event ends
  const warnKeptForEvent = (response) => {
    const kept = response?.data?.keptForEvent;
    if (kept?.length) showWarning(t('admin.groups.keptForEvent', { sides: kept.join(', ') }), 10000);
  };

  const addMemberMutation = useMutation({
    mutationFn: (data) => groupsAPI.addMember(editing.id, data),
    onSuccess: (response) => {
      warnKeptForEvent(response);
      queryClient.invalidateQueries(['group-members', editing?.id]);
      queryClient.invalidateQueries(['groups']);
      queryClient.invalidateQueries(['users']);
    },
    onError: (err) => {
      // OTS may have changed despite the error, so show its current member list
      queryClient.invalidateQueries(['group-members', editing?.id]);
      showError(err.response?.data?.error || t('admin.groups.failedAddMember'));
    },
  });

  const removeMemberMutation = useMutation({
    mutationFn: ({ username, direction }) => groupsAPI.removeMember(editing.id, username, direction),
    onSuccess: (response) => {
      warnKeptForEvent(response);
      queryClient.invalidateQueries(['group-members', editing?.id]);
      queryClient.invalidateQueries(['groups']);
      queryClient.invalidateQueries(['users']);
    },
    onError: (err) => {
      // OTS may have changed despite the error, so show its current member list
      queryClient.invalidateQueries(['group-members', editing?.id]);
      showError(err.response?.data?.error || t('admin.groups.failedRemoveMember'));
    },
  });

  const closeModal = () => {
    setShowModal(false);
    setEditing(null);
    setFormData({ name: '', displayName: '', description: '', active: true });
    setMemberSearch('');
    setError('');
  };

  const openCreate = () => {
    setEditing(null);
    setFormData({ name: '', displayName: '', description: '', active: true });
    setMemberSearch('');
    setError('');
    setShowModal(true);
  };

  const openEdit = (group) => {
    setEditing(group);
    setFormData({
      name: group.name || '',
      displayName: group.displayName || '',
      description: group.description || '',
      active: group.active !== false
    });
    setMemberSearch('');
    setError('');
    setShowModal(true);
  };

  const handleSubmit = (e) => {
    e.preventDefault();
    setError('');

    const submitData = {
      name: formData.name,
      displayName: formData.displayName || formData.name,
      description: formData.description,
      active: formData.active
    };

    if (editing) {
      updateMutation.mutate({ id: editing.id, data: submitData });
    } else {
      createMutation.mutate(submitData);
    }
  };

  // Merge OTS members into a per-user map with combined direction
  const memberMap = useMemo(() => {
    const map = {};
    const members = membersData?.members || [];
    for (const m of members) {
      if (!m.username) continue;
      if (map[m.username]) {
        if (map[m.username].direction !== m.direction) {
          map[m.username].direction = 'BOTH';
        }
      } else {
        map[m.username] = { ...m };
      }
    }
    return map;
  }, [membersData]);

  const allUsers = usersData?.users || [];

  // Build display list: current members first, then filtered non-members
  const displayUsers = useMemo(() => {
    // Without the user list: the members as OTS reports them (no ids, so no adding or direction changes)
    if (!canPickUsers) {
      return Object.values(memberMap).map(m => ({ id: m.username, username: m.username, isMember: true, direction: m.direction }));
    }
    const currentMembers = allUsers
      .filter(u => memberMap[u.username])
      .map(u => ({ ...u, isMember: true, direction: memberMap[u.username].direction }));

    const searchLower = memberSearch.toLowerCase();
    const nonMembers = memberSearch
      ? allUsers
          .filter(u => !memberMap[u.username])
          .filter(u =>
            u.username?.toLowerCase().includes(searchLower) ||
            u.callsign?.toLowerCase().includes(searchLower) ||
            u.firstName?.toLowerCase().includes(searchLower) ||
            u.lastName?.toLowerCase().includes(searchLower)
          )
          .slice(0, 20)
      : [];

    return [...currentMembers, ...nonMembers.map(u => ({ ...u, isMember: false, direction: 'BOTH' }))];
  }, [allUsers, memberMap, memberSearch, canPickUsers]);

  const handleDelete = async (group) => {
    if (!group.missingInOts) {
      const confirmed = await confirm(t('admin.groups.deleteConfirm', { name: group.name }), t('admin.groups.deleteGroup'));
      if (confirmed) deleteMutation.mutate(group.id);
      return;
    }
    let details = null;
    try {
      details = (await groupsAPI.getById(group.id)).data;
    } catch {
      // Fall back to the plain confirmation without the affected list
    }
    const lines = [t('admin.groups.removeConfirm', { name: group.name })];
    if (details) {
      lines.push(t('admin.groups.affectedMembers', { count: details.users?.length || 0 }));
      if (details.onboardingCodes?.length) {
        lines.push(t('admin.groups.affectedCodes', { names: details.onboardingCodes.map(c => c.name).join(', ') }));
      }
      if (details.eventTeams?.length) {
        lines.push(t('admin.groups.affectedTeams', { names: details.eventTeams.map(c => c.name).join(', ') }));
      }
    }
    const confirmed = await confirm(lines.join('\n'), t('admin.groups.removeFromPortal'));
    if (confirmed) deleteMutation.mutate(group.id);
  };

  const handleToggleMember = (user) => {
    if (memberMap[user.username]) {
      removeMemberMutation.mutate({ username: user.username, direction: memberMap[user.username].direction });
    } else {
      addMemberMutation.mutate({ userId: user.id, direction: 'BOTH' });
    }
  };

  const handleDirectionChange = (user, newDirection) => {
    addMemberMutation.mutate({ userId: user.id, direction: newDirection });
  };

  if (isLoading) return <div className="admin-page"><div className="loading-state">{t('common.loading')}</div></div>;

  const groups = groupsData?.groups || [];
  const total = groupsData?.total || 0;

  return (
    <div className="admin-page">
      <div className="admin-header">
        <h1>{t('admin.groups.title')}</h1>
        <div className="admin-actions">
          <input
            type="text"
            className="search-box"
            placeholder={t('admin.groups.searchPlaceholder')}
            value={search}
            onChange={(e) => setSearch(e.target.value)}
          />
          {canSync && (
            <button
              className="btn btn-secondary"
              onClick={() => syncMutation.mutate()}
              disabled={syncMutation.isPending}
            >
              {syncMutation.isPending ? t('common.syncing') : t('admin.groups.syncFromOts')}
            </button>
          )}
          {canEdit && (
            <button className="btn btn-primary" onClick={openCreate}>
              {t('admin.groups.addGroup')}
            </button>
          )}
        </div>
      </div>

      {syncMutation.isSuccess && (() => {
        const r = syncMutation.data?.data || {};
        return (
          <>
            <div className="alert alert-success" style={{ marginBottom: '1rem' }}>
              {r.synced !== undefined
                ? t('admin.groups.syncResult', { synced: r.synced, created: r.created, updated: r.updated })
                : t('admin.groups.syncSuccess')}
              {r.restored > 0 && (
                <div>{t('admin.groups.syncRestored', { count: r.restored, names: r.restoredGroups?.join(', ') })}</div>
              )}
            </div>
            {(r.markedMissing > 0 || r.missingCheckSkipped) && (
              <div className="alert alert-warning" style={{ marginBottom: '1rem' }}>
                {r.markedMissing > 0 && (
                  <div>{t('admin.groups.syncMissingWarning', { count: r.markedMissing, names: r.markedMissingGroups?.join(', ') })}</div>
                )}
                {r.missingCheckSkipped && (
                  <div>{t('admin.groups.syncCheckSkipped', { reason: t(`admin.groups.skipReason_${r.missingCheckSkipped}`, { defaultValue: r.missingCheckSkipped }) })}</div>
                )}
              </div>
            )}
          </>
        );
      })()}

      <div className="admin-table-container">
        {groups.length === 0 ? (
          <div className="empty-state">
            {debouncedSearch ? t('common.noResults') : t('admin.groups.noGroups')}
          </div>
        ) : (
          <table className="admin-table">
            <thead>
              <tr>
                <th>{t('common.name')}</th>
                <th>{t('admin.groups.displayName')}</th>
                <th>{t('common.active')}</th>
                <th>{t('common.users')}</th>
                <th>{t('admin.groups.onboardingCodes')}</th>
                <th>{t('admin.groups.lastSynced')}</th>
                <th>{t('common.actions')}</th>
              </tr>
            </thead>
            <tbody>
              {groups.map(group => (
                <tr key={group.id} style={group.missingInOts ? { opacity: 0.55 } : undefined}>
                  <td>
                    <strong
                      style={{ cursor: 'pointer', color: 'var(--text-link, #2563eb)' }}
                      onClick={() => openEdit(group)}
                    >
                      {group.name}
                    </strong>
                    {group.missingInOts && (
                      <span className="badge badge-warning" style={{ marginLeft: '0.5rem' }} title={t('admin.groups.notFoundInOtsHint')}>
                        {t('admin.groups.notFoundInOts')}
                      </span>
                    )}
                  </td>
                  <td>{group.displayName || '-'}</td>
                  <td>
                    <span className={`badge ${group.active ? 'badge-success' : 'badge-danger'}`}>
                      {group.active ? t('common.active') : t('common.inactive')}
                    </span>
                  </td>
                  <td>{group.userCount || 0}</td>
                  <td>{group.onboardingCodeCount || 0}</td>
                  <td>{group.syncedAt ? formatDateTime(group.syncedAt, dateFormat) : t('common.never')}</td>
                  <td>
                    <div className="table-actions">
                      <button className="btn btn-sm btn-secondary" onClick={() => openEdit(group)}>
                        {t('common.edit')}
                      </button>
                      {canDelete && (
                        <button className="btn btn-sm btn-danger" onClick={() => handleDelete(group)}>
                          {group.missingInOts ? t('admin.groups.removeFromPortal') : t('common.delete')}
                        </button>
                      )}
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
        {total > 0 && (
          <Pagination
            page={page}
            perPage={perPage}
            total={total}
            onPageChange={setPage}
            onPerPageChange={(size) => { setPerPage(size); setPage(1); }}
          />
        )}
      </div>

      {/* Combined Edit + Members Modal */}
      {showModal && (
        <div className="modal-overlay">
          <div className="modal" onClick={(e) => e.stopPropagation()} style={{ maxWidth: '650px' }}>
            <div className="modal-header">
              <h2>{editing ? t('admin.groups.manageGroup', { name: editing.name }) : t('admin.groups.createGroup')}</h2>
              <button className="modal-close" onClick={closeModal}>×</button>
            </div>
            <form onSubmit={handleSubmit}>
              <div className="modal-body">
                {error && <div className="alert alert-error">{error}</div>}

                <div className="form-group">
                  <label>{t('admin.groups.nameLabel')}</label>
                  <input
                    type="text"
                    value={formData.name}
                    onChange={(e) => setFormData({...formData, name: e.target.value})}
                    required
                    disabled={!!editing}
                  />
                  <span className="help-text">{editing ? t('admin.groups.nameCannotChange') : t('admin.groups.nameHelpCreate')}</span>
                </div>

                <div className="form-group">
                  <label>{t('admin.groups.displayNameLabel')}</label>
                  <input
                    type="text"
                    value={formData.displayName}
                    onChange={(e) => setFormData({...formData, displayName: e.target.value})}
                    disabled={!canEdit}
                  />
                  <span className="help-text">{t('admin.groups.displayNameHelp')}</span>
                </div>

                <div className="form-group">
                  <label>{t('admin.groups.descriptionLabel')}</label>
                  <textarea
                    value={formData.description}
                    onChange={(e) => setFormData({...formData, description: e.target.value})}
                    disabled={!canEdit}
                  />
                </div>

                <div className="form-group">
                  <label className="checkbox-label" style={{ display: 'flex', alignItems: 'center', gap: '0.5rem', cursor: 'pointer' }}>
                    <input
                      type="checkbox"
                      checked={formData.active}
                      onChange={(e) => setFormData({...formData, active: e.target.checked})}
                      disabled={!canEdit}
                      style={{ width: 'auto' }}
                    />
                    <span style={{ fontWeight: 'normal' }}>{t('common.active')}</span>
                  </label>
                  <span className="help-text">{t('admin.groups.inactiveHelp')}</span>
                </div>

                {canEdit && (
                  <div style={{ display: 'flex', gap: '0.5rem', marginBottom: '1.5rem' }}>
                    <button type="submit" className="btn btn-primary" disabled={createMutation.isPending || updateMutation.isPending}>
                      {createMutation.isPending ? t('admin.groups.creatingInOts') : updateMutation.isPending ? t('common.saving') : editing ? t('admin.groups.saveChanges') : t('admin.groups.createGroup')}
                    </button>
                  </div>
                )}

                {/* Members section - only show when editing */}
                {editing && canViewMembers && (
                  <div style={{ borderTop: '1px solid var(--border-color)', paddingTop: '1rem' }}>
                    <div className="form-group">
                      <label>{t('admin.groups.members')}</label>
                      {canPickUsers && (
                        <input
                          type="text"
                          placeholder={t('admin.groups.searchUsers')}
                          value={memberSearch}
                          onChange={(e) => setMemberSearch(e.target.value)}
                        />
                      )}
                      <span className="help-text">{t('admin.groups.membersHelp')}</span>
                      {canEditMembers && !canPickUsers && (
                        <span className="help-text" style={{ display: 'block' }}>{t('admin.permissions.needsView', { module: moduleLabel(t, 'users') })}</span>
                      )}
                      <span className="help-text" style={{ display: 'block' }}>{t('admin.groups.directionHelp')}</span>
                    </div>

                    {membersLoading ? (
                      <div className="loading-state">{t('admin.groups.loadingMembers')}</div>
                    ) : (
                      <div style={{ display: 'flex', flexDirection: 'column', gap: '0.5rem', maxHeight: '300px', overflowY: 'auto' }}>
                        {displayUsers.length === 0 && !memberSearch && (
                          <div style={{ color: 'var(--text-secondary)', fontSize: '0.875rem' }}>
                            {t('admin.groups.noMembers')}
                          </div>
                        )}
                        {displayUsers.length === 0 && memberSearch && (
                          <div style={{ color: 'var(--text-secondary)', fontSize: '0.875rem' }}>
                            {t('admin.groups.noMatchingUsers')}
                          </div>
                        )}
                        {displayUsers.map(user => {
                          const isMember = !!memberMap[user.username];
                          const currentDirection = memberMap[user.username]?.direction || 'BOTH';
                          return (
                            <div key={user.id} style={{ display: 'flex', alignItems: 'center', gap: '0.75rem' }}>
                              {/* Removing goes by username; adding needs the user's id from the user list */}
                              <input
                                type="checkbox"
                                checked={isMember}
                                onChange={() => handleToggleMember(user)}
                                disabled={!canEditMembers || (!isMember && !canPickUsers) || addMemberMutation.isPending || removeMemberMutation.isPending}
                              />
                              <span style={{ minWidth: '150px' }}>
                                {user.username}
                                {user.callsign ? ` (${user.callsign})` : ''}
                              </span>
                              {isMember && (
                                <select
                                  value={currentDirection}
                                  onChange={(e) => handleDirectionChange(user, e.target.value)}
                                  disabled={!canPickUsers || addMemberMutation.isPending || removeMemberMutation.isPending}
                                  style={{ padding: '0.25rem 0.5rem', fontSize: '0.85rem', background: 'var(--bg-input)', color: 'var(--text-primary)', border: '1px solid var(--border-input)', borderRadius: '4px' }}
                                >
                                  <option value="BOTH">{t('common.both')}</option>
                                  <option value="IN">{t('common.inOnly')}</option>
                                  <option value="OUT">{t('common.outOnly')}</option>
                                </select>
                              )}
                            </div>
                          );
                        })}
                      </div>
                    )}
                  </div>
                )}
              </div>

              <div className="modal-footer">
                <button type="button" className="btn btn-secondary" onClick={closeModal}>
                  {t('common.close')}
                </button>
              </div>
            </form>
          </div>
        </div>
      )}
    </div>
  );
}

export default GroupsList;
