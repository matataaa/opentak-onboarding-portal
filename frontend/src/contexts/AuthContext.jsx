import { createContext, useContext, useState, useEffect } from 'react';
import { authAPI, approvalsAPI } from '../services/api';
import i18n from '../i18n';

const AuthContext = createContext(null);

const NO_APPROVER = { data: { is_approver: false, pending_count: 0 } };

// Event leader sessions (only role event_leader) are denied by /approvals/check.
const isLeaderOnly = (roles) => roles?.length === 1 && roles[0] === 'event_leader';

const fetchApproverStatus = (perms) =>
  isLeaderOnly(perms?.roles)
    ? Promise.resolve(NO_APPROVER)
    : approvalsAPI.checkApproverStatus().catch(() => NO_APPROVER);

export const useAuth = () => {
  const context = useContext(AuthContext);
  if (!context) {
    throw new Error('useAuth must be used within an AuthProvider');
  }
  return context;
};

export const AuthProvider = ({ children }) => {
  const [user, setUser] = useState(null);
  const [loading, setLoading] = useState(true);
  const [permissions, setPermissions] = useState({ roles: [], modules: [], isAdmin: false });
  const [approverStatus, setApproverStatus] = useState({ isApprover: false, pendingCount: 0 });
  const [needsProfileCompletion, setNeedsProfileCompletion] = useState(false);
  const [needsPasswordSet, setNeedsPasswordSet] = useState(false);
  const [impersonating, setImpersonating] = useState(null);

  useEffect(() => {
    // Check if user is already logged in
    const storedUser = localStorage.getItem('user');
    const token = localStorage.getItem('access_token');

    if (storedUser && token) {
      try {
        setUser(JSON.parse(storedUser));
      } catch (e) {
        // Invalid stored user data, clear it
        localStorage.removeItem('user');
        setLoading(false);
        return;
      }

      // Set a timeout to ensure loading eventually finishes even if API hangs
      const timeoutId = setTimeout(() => {
        console.warn('Auth check timed out, using cached user data');
        setLoading(false);
      }, 10000); // 10 second timeout

      // Verify token is still valid and fetch permissions
      Promise.all([authAPI.getCurrentUser(), authAPI.getPermissions()])
        .then(async ([userResponse, permissionsResponse]) => {
          const approverResponse = await fetchApproverStatus(permissionsResponse.data);
          clearTimeout(timeoutId);
          const userData = userResponse.data;
          setUser(userData);
          localStorage.setItem('user', JSON.stringify(userData));
          setPermissions(permissionsResponse.data);
          setApproverStatus({
            isApprover: approverResponse.data.is_approver,
            pendingCount: approverResponse.data.pending_count
          });
          // Set UI language from user preference
          if (userData.language) {
            i18n.changeLanguage(userData.language);
          }
          // Check if OIDC user needs to set password
          if (userData.has_password === false) {
            setNeedsPasswordSet(true);
          }
          // Detect impersonation from server response
          if (userData.impersonatedBy) {
            setImpersonating({
              userId: userData.impersonatedBy,
              username: userData.impersonatedByUsername || '',
            });
          }
        })
        .catch(() => {
          clearTimeout(timeoutId);
          // Token invalid, clear storage
          logout();
        })
        .finally(() => {
          setLoading(false);
        });
    } else {
      setLoading(false);
    }
  }, []);

  const login = async (username, password) => {
    try {
      // Convert username to lowercase for consistency
      const response = await authAPI.login(username.toLowerCase().trim(), password);
      const { access_token, refresh_token, user: userData, needs_profile_completion } = response.data;

      localStorage.setItem('access_token', access_token);
      localStorage.setItem('refresh_token', refresh_token);
      localStorage.setItem('user', JSON.stringify(userData));

      // Fetch permissions and approver status from database after login, before the
      // user is set: setting the user lets the login page redirect (?next=), and pages
      // must not see a logged-in user without permissions (e.g. leader designations)
      try {
        const permResponse = await authAPI.getPermissions();
        const approverResponse = await fetchApproverStatus(permResponse.data);
        setPermissions(permResponse.data);
        setApproverStatus({
          isApprover: approverResponse.data.is_approver,
          pendingCount: approverResponse.data.pending_count
        });
      } catch (e) {
        console.error('Failed to fetch permissions:', e);
      }

      setUser(userData);
      setNeedsProfileCompletion(needs_profile_completion || false);
      setNeedsPasswordSet(userData.has_password === false);

      // Set UI language from user preference
      if (userData.language) {
        i18n.changeLanguage(userData.language);
      }

      return { success: true, needsProfileCompletion: needs_profile_completion || false };
    } catch (error) {
      return {
        success: false,
        error: error.response?.data?.error || 'Login failed',
        code: error.response?.data?.code
      };
    }
  };

  /**
   * Handle OIDC login — tokens are provided by the backend callback redirect.
   * Stores tokens, fetches user info and permissions.
   */
  const oidcLogin = async (accessToken, refreshToken) => {
    try {
      localStorage.setItem('access_token', accessToken);
      localStorage.setItem('refresh_token', refreshToken);

      // Fetch user info using the new token
      const [userResponse, permResponse] = await Promise.all([
        authAPI.getCurrentUser(),
        authAPI.getPermissions()
      ]);
      const approverResponse = await fetchApproverStatus(permResponse.data);

      const userData = userResponse.data;
      localStorage.setItem('user', JSON.stringify(userData));
      setUser(userData);
      setPermissions(permResponse.data);
      setApproverStatus({
        isApprover: approverResponse.data.is_approver,
        pendingCount: approverResponse.data.pending_count
      });
      setNeedsProfileCompletion(!userData.email || !userData.callsign);
      setNeedsPasswordSet(userData.has_password === false);

      // Set UI language from user preference
      if (userData.language) {
        i18n.changeLanguage(userData.language);
      }

      // Detect impersonation from server response
      if (userData.impersonatedBy) {
        setImpersonating({
          userId: userData.impersonatedBy,
          username: userData.impersonatedByUsername || '',
        });
      } else {
        setImpersonating(null);
      }

      return { success: true };
    } catch (error) {
      // Clean up on failure
      localStorage.removeItem('access_token');
      localStorage.removeItem('refresh_token');
      return {
        success: false,
        error: error.response?.data?.error || 'Failed to complete OIDC login'
      };
    }
  };

  const register = async (registrationData) => {
    try {
      const response = await authAPI.register(registrationData);
      return {
        success: true,
        message: response.data.message,
        autoApproved: response.data.auto_approved || false,
        pendingApproval: response.data.pending_approval || false,
        email: response.data.email
      };
    } catch (error) {
      return {
        success: false,
        error: error.response?.data?.error || 'Registration failed'
      };
    }
  };

  const logout = () => {
    localStorage.removeItem('access_token');
    localStorage.removeItem('refresh_token');
    localStorage.removeItem('user');
    sessionStorage.removeItem('admin_session');
    setUser(null);
    setPermissions({ roles: [], modules: [], isAdmin: false });
    setApproverStatus({ isApprover: false, pendingCount: 0 });
    setNeedsProfileCompletion(false);
    setNeedsPasswordSet(false);
    setImpersonating(null);
  };

  const startImpersonation = async (userId) => {
    if (impersonating) {
      return { success: false, error: 'Already impersonating a user' };
    }
    try {
      // Save current admin session
      sessionStorage.setItem('admin_session', JSON.stringify({
        access_token: localStorage.getItem('access_token'),
        refresh_token: localStorage.getItem('refresh_token'),
      }));

      const response = await authAPI.impersonate(userId);
      const { access_token, refresh_token } = response.data;
      const result = await oidcLogin(access_token, refresh_token);

      if (!result.success) {
        // Restore admin session on failure
        const saved = JSON.parse(sessionStorage.getItem('admin_session'));
        if (saved) {
          localStorage.setItem('access_token', saved.access_token);
          localStorage.setItem('refresh_token', saved.refresh_token);
        }
        sessionStorage.removeItem('admin_session');
        return result;
      }

      return { success: true };
    } catch (error) {
      // Restore admin session on failure
      const saved = sessionStorage.getItem('admin_session');
      if (saved) {
        const parsed = JSON.parse(saved);
        localStorage.setItem('access_token', parsed.access_token);
        localStorage.setItem('refresh_token', parsed.refresh_token);
      }
      sessionStorage.removeItem('admin_session');
      return {
        success: false,
        error: error.response?.data?.error || 'Failed to impersonate user'
      };
    }
  };

  const stopImpersonation = async () => {
    const saved = sessionStorage.getItem('admin_session');
    if (!saved) {
      // No saved admin session (e.g. tab was closed), just log out
      logout();
      return;
    }

    try {
      const { access_token, refresh_token } = JSON.parse(saved);
      sessionStorage.removeItem('admin_session');
      const result = await oidcLogin(access_token, refresh_token);
      if (!result.success) {
        logout();
      }
    } catch {
      sessionStorage.removeItem('admin_session');
      logout();
    }
  };

  const updateUser = async () => {
    try {
      const [userResponse, permResponse] = await Promise.all([
        authAPI.getCurrentUser(),
        authAPI.getPermissions()
      ]);
      const approverResponse = await fetchApproverStatus(permResponse.data);
      const userData = userResponse.data;
      setUser(userData);
      localStorage.setItem('user', JSON.stringify(userData));
      setPermissions(permResponse.data);
      setApproverStatus({
        isApprover: approverResponse.data.is_approver,
        pendingCount: approverResponse.data.pending_count
      });
      // Set UI language from user preference
      if (userData.language) {
        i18n.changeLanguage(userData.language);
      }
      // Check if profile is now complete
      if (userData.email && userData.callsign) {
        setNeedsProfileCompletion(false);
      }
      // Check if password is now set
      if (userData.has_password !== false) {
        setNeedsPasswordSet(false);
      }
    } catch (error) {
      console.error('Failed to update user:', error);
    }
  };

  const refreshApproverStatus = async () => {
    if (isLeaderOnly(permissions.roles)) return;
    try {
      const response = await approvalsAPI.checkApproverStatus();
      setApproverStatus({
        isApprover: response.data.is_approver,
        pendingCount: response.data.pending_count
      });
    } catch (error) {
      console.error('Failed to refresh approver status:', error);
    }
  };

  // Poll approver status every 30 seconds when user is logged in
  useEffect(() => {
    if (!user || isLeaderOnly(permissions.roles)) return;

    const pollInterval = setInterval(() => {
      // The kiosk can clear the session in this tab while user state is still set
      if (localStorage.getItem('access_token')) refreshApproverStatus();
    }, 30000); // 30 seconds

    return () => clearInterval(pollInterval);
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [user, permissions.roles]);

  const isAdmin = () => {
    // Check from database permissions (RBAC)
    return permissions.isAdmin || permissions.roles.includes('administrator');
  };

  const hasRole = (role) => {
    // Check from database permissions (RBAC)
    return permissions.roles.includes(role) || permissions.roles.includes('administrator');
  };

  const hasModuleAccess = (moduleName) => {
    // Check if user has access to a specific admin module (from database RBAC).
    // No administrator short-circuit: the server leaves disabled modules out of the list.
    return permissions.modules.includes(moduleName);
  };

  // A permission of the catalogue (app/permissions.py); the server leaves out those of disabled modules
  const can = (key) => (permissions.permissions || []).includes(key);

  const hasAnyAdminRole = () => {
    // Check if user has access to at least one admin module (from database RBAC)
    return permissions.isAdmin || permissions.modules.length > 0;
  };

  const isLeaderSession = isLeaderOnly(permissions.roles);
  const isEventLeader = (permissions.roles || []).includes('event_leader');
  // Personal leaders: normal sessions designated as leader of a team in an open event
  const leaderDesignations = permissions.leaderDesignations || [];

  const value = {
    user,
    loading,
    login,
    oidcLogin,
    register,
    logout,
    updateUser,
    isAdmin,
    hasRole,
    hasModuleAccess,
    hasAnyAdminRole,
    can,
    permissions,
    approverStatus,
    refreshApproverStatus,
    // Shared event-leader accounts have no email/callsign/password of their own
    // and must never be sent to the profile/password completion pages.
    isEventLeader,
    isLeaderSession,
    leaderDesignations,
    needsProfileCompletion: needsProfileCompletion && !isEventLeader,
    needsPasswordSet: needsPasswordSet && !isEventLeader,
    impersonating,
    startImpersonation,
    stopImpersonation,
  };

  return (
    <AuthContext.Provider value={value}>
      {children}
    </AuthContext.Provider>
  );
};

export default AuthContext;
