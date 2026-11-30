import { useState, useEffect } from 'react';
import { useQuery, useMutation, useQueryClient, keepPreviousData } from '@tanstack/react-query';
import { useNavigate } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { usersAPI, rolesAPI, groupsAPI } from '../../services/api';
import { formatDate, useDateFormat } from '../../utils/formatDate';
import { isValidNewPassword } from '../../utils/passwordRules';
import { isPrivilegedRole } from '../../utils/roles';
import { moduleLabel, warnIgnoredFields } from '../../utils/permissions';
import { useNotification } from '../../contexts/NotificationContext';
import { useAuth } from '../../contexts/AuthContext';
import '../../components/AdminTable.css';

function UsersList() {
  const { t } = useTranslation();
  const dateFormat = useDateFormat();
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const { showError, showSuccess, showWarning, confirm } = useNotification();
  const { hasRole, can, startImpersonation, user: currentUser } = useAuth();
  const canCreate = can('users.create');
  const canEditAccount = can('users.accounts.edit');
  const canAssignRoles = can('users.roles.assign');
  const canAssignGroups = can('users.groups.assign');
  const canResetPassword = can('users.password.reset');
  const canDelete = can('users.delete');
  const canImpersonate = can('users.impersonate');
  const canEdit = canEditAccount || canAssignRoles || canAssignGroups || canResetPassword;
  const canViewGroups = can('groups.view');
  const isProtectedTarget = (user) => !hasRole('administrator') && user.roles?.some(r => isPrivilegedRole(r.name));
  const [page, setPage] = useState(1);
  const [search, setSearch] = useState('');
  const [debouncedSearch, setDebouncedSearch] = useState('');
  const [showModal, setShowModal] = useState(false);
  const [editingUser, setEditingUser] = useState(null);
  const [formData, setFormData] = useState({
    username: '',
    email: '',
    firstName: '',
    lastName: '',
    callsign: '',
    password: '',
    expiryDate: '',
    roles: [],
    groups: []
  });
  const [error, setError] = useState('');

  // Debounce search input
  useEffect(() => {
    const timer = setTimeout(() => {
      setDebouncedSearch(search);
      setPage(1); // Reset to page 1 when search changes
    }, 500); // Wait 500ms after user stops typing

    return () => clearTimeout(timer);
  }, [search]);

  // Fetch users
  const { data: usersData, isLoading } = useQuery({
    queryKey: ['users', page, debouncedSearch],
    queryFn: async () => {
      const response = await usersAPI.getAll({ page, per_page: 20, search: debouncedSearch });
      return response.data;
    },
    // Keep showing the current rows while the next page/search loads, so the search box keeps focus
    placeholderData: keepPreviousData,
  });

  // Fetch roles for the form
  const { data: rolesData } = useQuery({
    queryKey: ['roles'],
    queryFn: async () => {
      const response = await rolesAPI.getAll();
      return response.data;
    },
  });

  // Fetch groups for the form (the list needs view access to OTS groups)
  const { data: groupsData } = useQuery({
    queryKey: ['groups'],
    queryFn: async () => {
      const response = await groupsAPI.getAll();
      return response.data;
    },
    enabled: canViewGroups,
  });

  // Name the groups OTS did not accept, and say so when OTS and the portal may now differ
  const mutationError = (err, fallback, notDoneKey) => {
    const data = err.response?.data;
    if (data?.otsMayDiffer) {
      queryClient.invalidateQueries({ queryKey: ['users'] });
    }
    if (data?.failedGroups?.length) {
      return t('admin.users.groupSyncFailed', { groups: data.failedGroups.join(', ') }) + ' ' +
        t(data.otsMayDiffer ? 'admin.users.otsMayDiffer' : notDoneKey);
    }
    const message = data?.error || fallback;
    if (!data?.otsMayDiffer) {
      return message;
    }
    return (/[.!?]$/.test(message) ? message : message + '.') + ' ' + t('admin.users.otsMayDiffer');
  };

  // Create mutation
  const createMutation = useMutation({
    mutationFn: (data) => usersAPI.create(data),
    onSuccess: (response) => {
      queryClient.invalidateQueries(['users']);
      queryClient.invalidateQueries(['groups']);
      queryClient.invalidateQueries(['group-members']);
      setShowModal(false);
      resetForm();
      showSuccess(t('admin.users.userCreated'));
      warnIgnoredFields(response, showWarning, t);
    },
    onError: (err) => {
      setError(mutationError(err, t('admin.users.failedCreate'), 'admin.users.userNotCreated'));
    },
  });

  // Update mutation
  const updateMutation = useMutation({
    mutationFn: ({ id, data }) => usersAPI.update(id, data),
    onSuccess: (response) => {
      queryClient.invalidateQueries(['users']);
      queryClient.invalidateQueries(['groups']);
      queryClient.invalidateQueries(['group-members']);
      setShowModal(false);
      resetForm();
      if (response.data?.passwordChanged) {
        showSuccess(t('admin.users.userUpdatedPassword'));
      } else {
        showSuccess(t('admin.users.userUpdated'));
      }
      warnIgnoredFields(response, showWarning, t);
      // Groups an event still needs stay in OTS until the event ends
      const kept = response.data?.keptForEvent;
      if (kept && Object.keys(kept).length) {
        showWarning(t('admin.users.keptForEvent', { groups: Object.keys(kept).join(', ') }), 10000);
      }
    },
    onError: (err) => {
      setError(mutationError(err, t('admin.users.failedUpdate'), 'admin.users.nothingChanged'));
    },
  });

  // Delete mutation
  const deleteMutation = useMutation({
    mutationFn: (id) => usersAPI.delete(id),
    onSuccess: () => {
      queryClient.invalidateQueries(['users']);
    },
    onError: (err) => {
      showError(err.response?.data?.error || t('admin.users.failedDelete'));
    },
  });

  const resetForm = () => {
    setFormData({
      username: '',
      email: '',
      firstName: '',
      lastName: '',
      callsign: '',
      password: '',
      expiryDate: '',
      roles: [],
      groups: []
    });
    setEditingUser(null);
    setError('');
  };

  const handleCreate = () => {
    resetForm();
    setShowModal(true);
  };

  const handleEdit = (user) => {
    setEditingUser(user);
    setFormData({
      username: user.username,
      email: user.email || '',
      firstName: user.firstName || '',
      lastName: user.lastName || '',
      callsign: user.callsign || '',
      password: '',
      expiryDate: user.expiryDate ? user.expiryDate.split('T')[0] : '',
      roles: user.roles?.map(r => r.name) || [],
      groups: user.groups?.map(g => ({ id: g.id, direction: g.direction || 'BOTH' })) || []
    });
    setError('');
    setShowModal(true);
  };

  const handleDelete = async (user) => {
    const confirmed = await confirm(
      t('admin.users.deleteConfirm', { username: user.username }),
      t('admin.users.deleteUser')
    );
    if (confirmed) {
      deleteMutation.mutate(user.id);
    }
  };

  const handleImpersonate = async (user) => {
    const confirmed = await confirm(
      t('admin.users.impersonateConfirm', { username: user.username }),
      t('admin.users.impersonateUser')
    );
    if (!confirmed) return;
    const result = await startImpersonation(user.id);
    if (result.success) {
      navigate('/dashboard');
    } else {
      showError(result.error || t('admin.users.failedUpdate'));
    }
  };

  const handleSubmit = (e) => {
    e.preventDefault();
    setError('');

    const username = formData.username.toLowerCase().trim();

    // Only validate the username when creating; on edit the field is disabled
    // and legacy names (e.g. created in OTS) must not block saving.
    if (!editingUser) {
      // Validate username format (only letters and numbers, no spaces, underscores, dashes, or special chars)
      const usernamePattern = /^[a-z0-9]+$/;
      if (!usernamePattern.test(username)) {
        setError(t('auth.usernameOnlyLetters'));
        return;
      }

      // Validate username length
      if (username.length < 3 || username.length > 32) {
        setError(t('auth.usernameLength'));
        return;
      }
    }

    // Validate password if provided
    if (formData.password) {
      if (formData.password.length < 8) {
        setError(t('auth.passwordTooShort'));
        return;
      }
      if (!isValidNewPassword(formData.password)) {
        setError(t('auth.passwordNoSpecial'));
        return;
      }
    }

    // Ensure roles data is loaded before submitting
    if (!rolesData?.roles) {
      setError(t('admin.users.rolesNotLoaded'));
      return;
    }

    // Convert role names to role IDs for the backend
    const roleIds = formData.roles
      .map(roleName => {
        const role = rolesData.roles.find(r => r.name === roleName);
        return role?.id;
      })
      .filter(id => id !== undefined);

    const submitData = {
      username: username,
      email: formData.email,
      firstName: formData.firstName,
      lastName: formData.lastName,
      callsign: formData.callsign,
      password: formData.password,
      expiryDate: formData.expiryDate || null,
      roleIds: roleIds,
      groups: formData.groups
    };

    // Remove password if empty on update
    if (editingUser && !submitData.password) {
      delete submitData.password;
    }

    // Leave out what this user may not set, so the server has nothing to ignore
    const editable = fieldEditable();
    Object.keys(submitData).forEach((field) => {
      if (field !== 'username' && !editable[field]) delete submitData[field];
    });

    if (editingUser) {
      updateMutation.mutate({ id: editingUser.id, data: submitData });
    } else {
      if (!submitData.password) {
        setError(t('admin.users.passwordRequired'));
        return;
      }
      createMutation.mutate(submitData);
    }
  };

  // Which form fields the current user may set (the server drops the rest)
  const fieldEditable = () => {
    const ownProfile = editingUser && editingUser.id === currentUser?.id;
    const basics = !editingUser || canEditAccount || ownProfile;
    return {
      email: !editingUser || ownProfile || (canEditAccount && canResetPassword),
      firstName: basics,
      lastName: basics,
      callsign: basics,
      expiryDate: !editingUser || canEditAccount,
      password: !editingUser || canResetPassword,
      roleIds: canAssignRoles,
      // Groups can only be picked from the list, which needs view access to OTS groups
      groups: canAssignGroups && canViewGroups,
    };
  };

  const handleRoleToggle = (roleName) => {
    setFormData(prev => ({
      ...prev,
      roles: prev.roles.includes(roleName)
        ? prev.roles.filter(r => r !== roleName)
        : [...prev.roles, roleName]
    }));
  };

  if (isLoading) {
    return <div className="admin-page"><div className="loading-state">{t('common.loading')}</div></div>;
  }

  const users = usersData?.users || [];
  const total = usersData?.total || 0;
  const editable = fieldEditable();
  const perPage = usersData?.per_page || 20;
  const totalPages = Math.ceil(total / perPage);

  return (
    <div className="admin-page">
      <div className="admin-header">
        <h1>{t('admin.users.title')}</h1>
        <div className="admin-actions">
          <input
            type="text"
            className="search-box"
            placeholder={t('admin.users.searchPlaceholder')}
            value={search}
            onChange={(e) => setSearch(e.target.value)}
          />
          {canCreate && (
            <button className="btn btn-primary" onClick={handleCreate}>
              {t('admin.users.addUser')}
            </button>
          )}
        </div>
      </div>

      <div className="admin-table-container">
        {users.length === 0 ? (
          <div className="empty-state">
            {debouncedSearch ? t('common.noResults') : t('admin.users.noUsers')}
          </div>
        ) : (
          <>
            <table className="admin-table">
              <thead>
                <tr>
                  <th>{t('admin.users.username')}</th>
                  <th>{t('admin.users.name')}</th>
                  <th>{t('admin.users.email')}</th>
                  <th>{t('admin.users.callsign')}</th>
                  <th>{t('admin.users.roles')}</th>
                  <th>{t('admin.users.expiryDate')}</th>
                  {(canEdit || canDelete || canImpersonate) && <th>{t('common.actions')}</th>}
                </tr>
              </thead>
              <tbody>
                {users.map(user => (
                  <tr key={user.id}>
                    <td>{user.username}</td>
                    <td>{user.firstName} {user.lastName}</td>
                    <td>{user.email}</td>
                    <td>{user.callsign}</td>
                    <td>
                      {user.roles?.map(role => (
                        <span key={role.name} className="badge badge-primary">
                          {role.displayName || role.name}
                        </span>
                      ))}
                    </td>
                    <td>{user.expiryDate ? formatDate(user.expiryDate, dateFormat) : t('common.never')}</td>
                    {(canEdit || canDelete || canImpersonate) && (
                      <td>
                        <div className="table-actions">
                          {canEdit && (!isProtectedTarget(user) || user.id === currentUser?.id) && (
                            <button className="btn btn-sm btn-secondary" onClick={() => handleEdit(user)}>
                              {t('common.edit')}
                            </button>
                          )}
                          {canImpersonate && user.id !== currentUser?.id && (
                            <button className="btn btn-sm btn-warning" onClick={() => handleImpersonate(user)}>
                              {t('admin.users.impersonate')}
                            </button>
                          )}
                          {canDelete && !isProtectedTarget(user) && (
                            <button className="btn btn-sm btn-danger" onClick={() => handleDelete(user)}>
                              {t('common.delete')}
                            </button>
                          )}
                        </div>
                      </td>
                    )}
                  </tr>
                ))}
              </tbody>
            </table>

            {totalPages > 1 && (
              <div className="pagination">
                <button
                  className="btn btn-secondary btn-sm"
                  disabled={page === 1}
                  onClick={() => setPage(p => p - 1)}
                >
                  {t('common.previous')}
                </button>
                <span className="pagination-info">
                  {t('admin.users.pageInfo', { page, totalPages, total })}
                </span>
                <button
                  className="btn btn-secondary btn-sm"
                  disabled={page === totalPages}
                  onClick={() => setPage(p => p + 1)}
                >
                  {t('common.next')}
                </button>
              </div>
            )}
          </>
        )}
      </div>

      {/* Create/Edit Modal */}
      {showModal && (
        <div className="modal-overlay">
          <div className="modal" onClick={(e) => e.stopPropagation()}>
            <div className="modal-header">
              <h2>{editingUser ? t('admin.users.editUser') : t('admin.users.createUser')}</h2>
              <button className="modal-close" onClick={() => setShowModal(false)}>×</button>
            </div>
            <form onSubmit={handleSubmit}>
              <div className="modal-body">
                {error && <div className="alert alert-error">{error}</div>}

                <div className="form-group">
                  <label>{t('admin.users.usernameLabel')}</label>
                  <input
                    type="text"
                    value={formData.username}
                    onChange={(e) => setFormData({ ...formData, username: e.target.value })}
                    required
                    disabled={!!editingUser}
                    minLength={3}
                    maxLength={32}
                  />
                  <span className="help-text">{editingUser ? t('admin.users.usernameImmutable') : t('admin.users.usernameHelp')}</span>
                </div>

                <div className="form-group">
                  <label>{t('admin.users.emailLabel')}</label>
                  <input
                    type="email"
                    value={formData.email}
                    onChange={(e) => setFormData({ ...formData, email: e.target.value })}
                    required
                    disabled={!editable.email}
                  />
                </div>

                <div className="form-group">
                  <label>{t('admin.users.firstNameLabel')}</label>
                  <input
                    type="text"
                    value={formData.firstName}
                    onChange={(e) => setFormData({ ...formData, firstName: e.target.value })}
                    required
                    disabled={!editable.firstName}
                  />
                </div>

                <div className="form-group">
                  <label>{t('admin.users.lastNameLabel')}</label>
                  <input
                    type="text"
                    value={formData.lastName}
                    onChange={(e) => setFormData({ ...formData, lastName: e.target.value })}
                    required
                    disabled={!editable.lastName}
                  />
                </div>

                <div className="form-group">
                  <label>{t('admin.users.callsignLabel')}</label>
                  <input
                    type="text"
                    value={formData.callsign}
                    onChange={(e) => setFormData({ ...formData, callsign: e.target.value })}
                    required
                    disabled={!editable.callsign}
                  />
                </div>

                <div className="form-group">
                  <label>{t('admin.users.passwordLabel')} {!editingUser && '*'}</label>
                  <input
                    type="password"
                    value={formData.password}
                    onChange={(e) => setFormData({ ...formData, password: e.target.value })}
                    required={!editingUser}
                    disabled={!editable.password}
                  />
                  <span className="help-text">
                    {t('admin.users.passwordHelp')}
                  </span>
                </div>

                <div className="form-group">
                  <label>{t('admin.users.expiryDateLabel')}</label>
                  <input
                    type="date"
                    value={formData.expiryDate}
                    onChange={(e) => setFormData({ ...formData, expiryDate: e.target.value })}
                    disabled={!editable.expiryDate}
                  />
                  <span className="help-text">{t('admin.users.expiryDateHelp')}</span>
                </div>

                <div className="form-group">
                  <label>{t('admin.users.roles')}</label>
                  <div style={{ display: 'flex', flexDirection: 'column', gap: '0.5rem' }}>
                    {rolesData?.roles?.filter(role => hasRole('administrator') || !isPrivilegedRole(role.name)).map(role => (
                      <label
                        key={role.name}
                        style={{ display: 'flex', alignItems: 'center', gap: '0.5rem', fontWeight: 'normal' }}
                        title={role.assignable === false ? t('admin.permissions.roleBeyondLevel') : undefined}
                      >
                        <input
                          type="checkbox"
                          checked={formData.roles.includes(role.name)}
                          onChange={() => handleRoleToggle(role.name)}
                          disabled={!editable.roleIds || role.assignable === false}
                        />
                        {role.displayName || role.name}
                      </label>
                    ))}
                  </div>
                </div>

                <div className="form-group">
                  <label>{t('admin.users.otsGroups')}</label>
                  {!canViewGroups ? (
                    <div>
                      {formData.groups.length > 0 && (
                        <div>
                          {(editingUser?.groups || []).map(g => (
                            <span key={g.id} className="badge badge-success">{g.displayName || g.name}</span>
                          ))}
                        </div>
                      )}
                      <span className="help-text">{t('admin.permissions.needsView', { module: moduleLabel(t, 'groups') })}</span>
                    </div>
                  ) : groupsData?.groups?.length > 0 ? (
                    <div style={{ display: 'flex', flexDirection: 'column', gap: '0.5rem' }}>
                      {groupsData.groups.filter(g => g.missingInOts ? formData.groups.some(fg => fg.id === g.id) : g.active).map(group => {
                        const groupEntry = formData.groups.find(fg => fg.id === group.id);
                        const isSelected = !!groupEntry;
                        return (
                          <div key={group.id} style={{ display: 'flex', alignItems: 'center', gap: '0.75rem' }}>
                            <input
                              type="checkbox"
                              checked={isSelected}
                              disabled={!editable.groups || (group.missingInOts && !isSelected)}
                              onChange={() => setFormData(prev => ({
                                ...prev,
                                groups: isSelected
                                  ? prev.groups.filter(fg => fg.id !== group.id)
                                  : [...prev.groups, { id: group.id, direction: 'BOTH' }]
                              }))}
                            />
                            <span style={{ minWidth: '120px' }}>{group.displayName || group.name}</span>
                            {group.missingInOts && (
                              <span className="badge badge-warning" title={t('admin.groups.notFoundInOtsHint')}>
                                {t('admin.groups.notFoundInOts')}
                              </span>
                            )}
                            {isSelected && (
                              <select
                                value={groupEntry.direction}
                                disabled={!editable.groups || group.missingInOts}
                                onChange={(e) => setFormData(prev => ({
                                  ...prev,
                                  groups: prev.groups.map(fg =>
                                    fg.id === group.id ? { ...fg, direction: e.target.value } : fg
                                  )
                                }))}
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
                  ) : (
                    <div style={{ color: 'var(--text-secondary)', fontSize: '0.875rem' }}>
                      {t('admin.users.noGroupsAvailable')}
                    </div>
                  )}
                  <span className="help-text">{t('admin.users.otsGroupsHelp')}</span>
                  <span className="help-text" style={{ display: 'block' }}>{t('admin.groups.directionHelp')}</span>
                </div>
              </div>

              <div className="modal-footer">
                <button type="button" className="btn btn-secondary" onClick={() => setShowModal(false)}>
                  {t('common.cancel')}
                </button>
                <button
                  type="submit"
                  className="btn btn-primary"
                  disabled={createMutation.isPending || updateMutation.isPending}
                >
                  {editingUser ? t('admin.users.updateUser') : t('admin.users.createUser')}
                </button>
              </div>
            </form>
          </div>
        </div>
      )}
    </div>
  );
}

export default UsersList;
