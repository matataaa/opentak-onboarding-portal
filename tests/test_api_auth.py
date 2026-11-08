"""
Tests for authentication API endpoints
"""
import pytest
import requests_mock


class TestAuthLogin:
    """Test /auth/login endpoint"""

    def test_login_success(self, client, db):
        """Test successful login"""
        # Create test user in database
        from app.models import UserModel, UserRoleModel

        # Create user role
        role = UserRoleModel.query.filter_by(name='user').first()
        if not role:
            role = UserRoleModel.create_role(name='user', description='User role')

        # Create user
        user = UserModel.query.filter_by(username='testuser').first()
        if not user:
            user = UserModel.create_user(
                username='testuser',
                email='test@example.com',
                firstname='Test',
                lastname='User',
                callsign='TEST'
            )
            user.roles.append(role)
            db.session.commit()

        with requests_mock.Mocker() as m:
            # Mock OTS login response
            m.post('http://localhost:8080/api/login', json={
                'token': 'mock-token',
                'user': {
                    'username': 'testuser',
                    'email': 'test@example.com',
                    'roles': ['user']
                }
            })

            # Mock OTS get_me response
            m.get('http://localhost:8080/api/me', json={
                'username': 'testuser',
                'email': 'test@example.com',
                'callsign': 'TEST',
                'firstName': 'Test',
                'lastName': 'User',
                'roles': ['user']
            })

            response = client.post('/api/v1/auth/login', json={
                'username': 'testuser',
                'password': 'password'
            })

            # Debug output
            if response.status_code != 200:
                print(f"Login failed with status {response.status_code}")
                print(f"Response: {response.get_json()}")

            assert response.status_code == 200
            data = response.get_json()
            assert 'access_token' in data
            assert 'refresh_token' in data
            assert 'user' in data

    def test_login_missing_credentials(self, client):
        """Test login with missing credentials"""
        response = client.post('/api/v1/auth/login', json={
            'username': 'testuser'
        })

        assert response.status_code == 400
        data = response.get_json()
        assert 'error' in data

    def test_login_invalid_credentials(self, client):
        """Test login with invalid credentials"""
        with requests_mock.Mocker() as m:
            # Mock OTS 401 response
            m.post('http://localhost:8080/api/login', status_code=401)

            response = client.post('/api/v1/auth/login', json={
                'username': 'baduser',
                'password': 'badpass'
            })

            assert response.status_code == 401
            data = response.get_json()
            assert 'error' in data


class TestAuthMe:
    """Test /auth/me endpoint"""

    def test_get_current_user_success(self, client, auth_headers):
        """Test getting current user with valid token"""
        print(f"Auth headers: {auth_headers}")
        response = client.get('/api/v1/auth/me', headers=auth_headers)

        if response.status_code != 200:
            print(f"Failed with status {response.status_code}")
            print(f"Response: {response.get_json()}")

        assert response.status_code == 200
        data = response.get_json()
        assert 'username' in data
        assert 'email' in data

    def test_get_current_user_no_auth(self, client):
        """Test getting current user without authentication"""
        response = client.get('/api/v1/auth/me')

        assert response.status_code == 401


class TestAuthRegister:
    """Test /auth/register endpoint"""

    def test_register_with_invalid_code(self, client):
        """Test registration with invalid onboarding code"""
        response = client.post('/api/v1/auth/register', json={
            'username': 'newuser',
            'password': 'password',
            'email': 'new@example.com',
            'firstName': 'New',
            'lastName': 'User',
            'callsign': 'NEW',
            'onboardingCode': 'INVALID'
        })

        assert response.status_code == 400
        data = response.get_json()
        assert 'error' in data

    def test_register_missing_fields(self, client):
        """Test registration with missing required fields"""
        response = client.post('/api/v1/auth/register', json={
            'username': 'newuser',
            'password': 'password'
        })

        assert response.status_code == 400
        data = response.get_json()
        assert 'error' in data


class TestAuthLoginUsernameCase:
    """OTS accepts the username case-insensitively; the portal must find the same user"""

    def test_login_with_capitals_uses_existing_lowercase_user(self, client, db):
        from app.models import UserModel

        user = UserModel.query.filter_by(username='caseuser').first()
        if not user:
            user = UserModel.create_user(
                username='caseuser',
                email='caseuser@example.com',
                firstname='Case',
                lastname='User',
                callsign='CASE'
            )
            db.session.commit()

        with requests_mock.Mocker() as m:
            m.post('http://localhost:8080/api/login', json={'token': 'mock-token'})
            m.get('http://localhost:8080/api/me', json={
                'username': 'caseuser',
                'email': 'caseuser@example.com',
                'roles': ['user']
            })

            response = client.post('/api/v1/auth/login', json={
                'username': ' CaseUser ',
                'password': 'password'
            })

        assert response.status_code == 200
        assert response.get_json()['user']['username'] == 'caseuser'
        assert UserModel.query.filter(db.func.lower(UserModel.username) == 'caseuser').count() == 1


class TestAuthLoginOtsUsernameNotLowercase:
    """OTS looks accounts up by exact name, so the portal refuses OTS names with capitals"""

    def _login(self, client, me, typed='lcbob'):
        with requests_mock.Mocker() as m:
            m.post('http://localhost:8080/api/login', json={'token': 'mock-token'})
            m.get('http://localhost:8080/api/me', json=me)
            return client.post('/api/v1/auth/login', json={'username': typed, 'password': 'password'})

    def _cleanup(self, db, username):
        from app.models import UserModel
        user = UserModel.query.filter_by(username=username).first()
        if user:
            db.session.delete(user)
            db.session.commit()

    def test_capitals_refused_without_creating_local_user(self, client, db):
        from app.models import UserModel
        self._cleanup(db, 'lcbob')
        response = self._login(client, {'username': 'LcBob', 'email': 'lcbob@example.com', 'roles': []}, typed='LcBob')
        assert response.status_code == 403
        data = response.get_json()
        assert data['code'] == 'ots_username_not_lowercase'
        assert 'access_token' not in data and 'refresh_token' not in data
        assert UserModel.query.filter(db.func.lower(UserModel.username) == 'lcbob').count() == 0

    def test_capitals_refused_leaves_existing_local_user_unchanged(self, client, db):
        from app.models import GroupUserAssociation, OTSGroupModel, UserModel
        self._cleanup(db, 'lcbob')
        UserModel.create_user(username='lcbob', email='old@example.com', callsign='OLD')
        try:
            response = self._login(client, {
                'username': 'LcBob', 'email': 'new@example.com', 'callsign': 'NEW',
                'roles': [{'name': 'administrator'}], 'groups': [{'name': 'lcbob_grp'}]})
            assert response.status_code == 403
            assert response.get_json()['code'] == 'ots_username_not_lowercase'
            db.session.expire_all()
            user = UserModel.query.filter_by(username='lcbob').one()
            assert user.email == 'old@example.com'
            assert user.callsign == 'OLD'
            assert [r.name for r in user.roles] == []
            assert GroupUserAssociation.query.filter_by(user_id=user.id).count() == 0
            assert OTSGroupModel.get_by_name('lcbob_grp') is None
        finally:
            self._cleanup(db, 'lcbob')

    def test_lowercase_name_logs_in(self, client, db):
        self._cleanup(db, 'lcbob')
        try:
            response = self._login(client, {'username': 'lcbob', 'email': 'lcbob@example.com', 'roles': []})
            assert response.status_code == 200
            assert 'access_token' in response.get_json()
        finally:
            self._cleanup(db, 'lcbob')

    def test_missing_username_logs_in(self, client, db):
        self._cleanup(db, 'lcbob')
        try:
            response = self._login(client, {'email': 'lcbob@example.com', 'roles': []})
            assert response.status_code == 200
            assert 'access_token' in response.get_json()
        finally:
            self._cleanup(db, 'lcbob')
