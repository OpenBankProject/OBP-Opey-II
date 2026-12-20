import pytest
import os
from unittest.mock import AsyncMock, Mock, patch
from pathlib import Path
import sys

# Add src to Python path
sys.path.insert(0, str(Path(__file__).parent.parent.parent / "src"))

# Set environment variables before importing modules
os.environ.setdefault('SESSION_SECRET_KEY', 'test-secret-key')
os.environ.setdefault('OBP_BASE_URL', 'https://test-api.example.com')
os.environ.setdefault('OBP_CONSUMER_KEY', 'test-consumer-key')

from auth.auth import BaseAuth, AuthConfig, OBPConsentAuth, OBPBearerAuth
from auth.usage_tracker import AnonymousUsageTracker
from auth.session import SessionData


class TestBaseAuth:
    def test_init(self):
        auth = BaseAuth()
        assert auth.async_requests_client is None

    def test_construct_headers_raises_not_implemented(self):
        auth = BaseAuth()
        with pytest.raises(NotImplementedError):
            auth.construct_headers()


class TestAuthConfig:
    def test_init_with_auth_types(self):
        mock_auth = Mock(spec=BaseAuth)
        config = AuthConfig()
        config.register_auth_strategy('consent', mock_auth)
        assert config.auth_strategies['consent'] == mock_auth


class TestOBPConsentAuth:
    @patch.dict(os.environ, {'OBP_BASE_URL': 'https://test.com', 'OBP_CONSUMER_KEY': 'test-key'})
    def test_init(self):
        auth = OBPConsentAuth()
        assert auth.base_uri == 'https://test.com'
        assert auth.opey_consumer_key == 'test-key'

    @patch.dict(os.environ, {'OBP_BASE_URL': 'https://test.com', 'OBP_CONSUMER_KEY': 'test-key'})
    def test_construct_headers(self):
        auth = OBPConsentAuth()
        headers = auth.construct_headers("test-token")
        assert headers['Consent-Id'] == "test-token"
        assert headers['Consumer-Key'] == "test-key"

    # With consumer_validation_method_for_consent=CLIENT_CREDENTIALS_TOKEN, OBP-API accepts a Consent only with the
    # client-credentials token of the app the Consent was given to: Opey sends its own with every consent call.
    @patch.dict(os.environ, {'OBP_BASE_URL': 'https://test.com', 'OBP_CONSUMER_KEY': 'test-key'})
    @pytest.mark.asyncio
    async def test_consent_headers_carry_opeys_client_credentials_token(self):
        auth = OBPConsentAuth()
        with patch('auth.auth.service_token_provider') as provider:
            provider.is_configured.return_value = True
            provider.get_token = AsyncMock(return_value='opey-service-token')
            headers = await auth.aconstruct_headers("test-token")
        assert headers == {'Consent-Id': "test-token", 'Consumer-Key': "test-key", 'Authorization': 'Bearer opey-service-token'}

    @patch.dict(os.environ, {'OBP_BASE_URL': 'https://test.com', 'OBP_CONSUMER_KEY': 'test-key'})
    @pytest.mark.asyncio
    async def test_consent_headers_go_without_a_token_when_opey_has_none(self):
        auth = OBPConsentAuth()
        with patch('auth.auth.service_token_provider') as provider:
            provider.is_configured.return_value = False
            provider.get_token = AsyncMock()
            headers = await auth.aconstruct_headers("test-token")
        assert 'Authorization' not in headers
        provider.get_token.assert_not_called()

    @patch.dict(os.environ, {'OBP_BASE_URL': 'https://test.com', 'OBP_CONSUMER_KEY': 'test-key'})
    @pytest.mark.asyncio
    async def test_consent_headers_go_without_a_token_when_the_fetch_fails(self):
        auth = OBPConsentAuth()
        with patch('auth.auth.service_token_provider') as provider:
            provider.is_configured.return_value = True
            provider.get_token = AsyncMock(return_value=None)
            headers = await auth.aconstruct_headers("test-token")
        assert 'Authorization' not in headers


class TestUsageTracker:
    def test_init_defaults(self):
        tracker = AnonymousUsageTracker()
        assert tracker.anonymous_token_limit == 10000
        assert tracker.anonymous_request_limit == 20

    # def test_update_token_usage(self):
    #     tracker = AnonymousUsageTracker()
    #     session = SessionData(is_anonymous=True, token_usage=100)
    #     updated = tracker.update_token_usage(session, 50)
    #     assert updated.token_usage == 150


class TestSessionData:
    def test_defaults(self):
        session = SessionData()
        assert session.consent_id is None
        assert session.is_anonymous is False
        assert session.token_usage == 0
        assert session.request_count == 0


class TestCurrentUserUrl:
    """The current-user check calls OBP-API v5.1.0, written in the code and not read from a setting."""

    ENV = {'OBP_BASE_URL': 'https://test.com', 'OBP_CONSUMER_KEY': 'test-key'}

    def test_a_consent_auth_calls_users_current_on_v510(self, monkeypatch):
        monkeypatch.delenv('OBP_API_VERSION', raising=False)
        with patch.dict(os.environ, self.ENV):
            assert OBPConsentAuth().current_user_url == 'https://test.com/obp/v5.1.0/users/current'

    def test_a_bearer_auth_calls_users_current_on_v510(self, monkeypatch):
        monkeypatch.delenv('OBP_API_VERSION', raising=False)
        with patch.dict(os.environ, self.ENV):
            assert OBPBearerAuth().current_user_url == 'https://test.com/obp/v5.1.0/users/current'

    def test_the_obp_api_version_setting_is_ignored(self, monkeypatch):
        monkeypatch.setenv('OBP_API_VERSION', 'v4.0.0')
        with patch.dict(os.environ, self.ENV):
            assert '/obp/v5.1.0/users/current' in OBPConsentAuth().current_user_url
            assert '/obp/v5.1.0/users/current' in OBPBearerAuth().current_user_url
