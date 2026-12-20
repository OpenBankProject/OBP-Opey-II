import jwt
from jwt import PyJWKClient
import os
import requests
import logging
import aiohttp
import json
from typing import Dict, Optional

from dotenv import load_dotenv
load_dotenv()

from auth.service_token import service_token_provider

logger = logging.getLogger('__main__.' + __name__)

# The OBP-API call that tells who a Consent-Id or a bearer token belongs to. Its version is written here, not read
# from a setting: Opey only calls OBP-API on v5.1.0 or newer.
CURRENT_USER_PATH = '/obp/v5.1.0/users/current'
# The person's own Consents, each with its consent reference id: what Opey logs to name a Consent, because a consent id
# is a credential and is never logged. Get Consent By Consent Id (v5.1.0) does not return the consent reference id.
MY_CONSENTS_PATH = '/obp/v5.1.0/my/consents'
MY_CONSENTS_PAGE = 50
MY_CONSENTS_MAX_PAGES = 10

class BaseAuth():
    def __init__(self, async_requests_client: Optional[aiohttp.ClientSession] = None):
        """
        Initialize the authentication service with an aiohttp ClientSession.

        This constructor sets up the authentication service with a client session for making
        asynchronous HTTP requests.

        Args:
            async_requests_client (aiohttp.ClientSession): An instance of aiohttp.ClientSession
                to be used for making asynchronous HTTP requests to the API.
        """
        self.async_requests_client = async_requests_client

    async def get_client(self):
        if not self.async_requests_client:
            self.async_requests_client = aiohttp.ClientSession()
        return self.async_requests_client
    
    def construct_headers(self, token: Optional[str] = None) -> Dict[str, str]:
        """
        Constructs the nessecary HTTP auth headers for a given auth method
        """
        raise NotImplementedError

    async def aconstruct_headers(self, token: Optional[str] = None) -> Dict[str, str]:
        """
        The same headers, for code that can await: a method that needs to fetch something for its headers overrides it.
        """
        return self.construct_headers(token)
    
    # Asynchronous method to check if the token is valid
    async def acheck_auth(self, token: Optional[str] = None) -> bool:
        raise NotImplementedError
    
    async def get_current_user(self, token: Optional[str] = None) -> Optional[dict]:
        """
        Retrieve the current user ID associated with the provided token.
        """
        raise NotImplementedError
    

class AuthConfig:
    # This class is used to store different types of authentication methods


    def __init__(self):
        self.auth_strategies: Dict['str', BaseAuth] = {}

    def register_auth_strategy(self, name: str, auth_strategy: BaseAuth):
        """
        Register a new authentication strategy.
        
        Args:
            name (str): The name of the authentication strategy.
            auth_strategy (BaseAuth): An instance of a class that inherits from BaseAuth.
        """
        if not isinstance(auth_strategy, BaseAuth):
            raise TypeError(f"{name} must be an instance of BaseAuth")
        self.auth_strategies[name] = auth_strategy

    
class OBPConsentAuth(BaseAuth):
    def __init__(self, consent_id: str | None = None, *args, **kwargs):
        super().__init__(*args, **kwargs)

        # Load the base URI and consumer key from the environment variables
        self.base_uri = os.getenv('OBP_BASE_URL')
        if not self.base_uri:
            raise ValueError('OBP_BASE_URL not set in environment variables')

        self.token = consent_id if consent_id else None
        
        # Get the consumer key from the environment variables
        self.opey_consumer_key = os.getenv('OBP_CONSUMER_KEY')
        if not self.opey_consumer_key:
            raise ValueError('OBP_CONSUMER_KEY not set in environment variables')
        
        self.current_user_url = self.base_uri + CURRENT_USER_PATH
        self.my_consents_url = self.base_uri + MY_CONSENTS_PATH

        self.current_user_id = None
        # Names the Consent in logs; looked up once the Consent is checked (find_consent_reference_id)
        self.consent_reference_id: str | None = None

    async def find_consent_reference_id(self) -> str | None:
        """
        Look up the consent reference id of this Consent among the person's own Consents, and keep it, so logs can name
        the Consent without its consent id. None when OBP-API does not list it; the lookup is never a reason to refuse.
        """
        if self.consent_reference_id or not self.token:
            return self.consent_reference_id
        client = await self.get_client()
        headers = await self.aconstruct_headers(self.token)
        for page in range(MY_CONSENTS_MAX_PAGES):
            params = {'limit': str(MY_CONSENTS_PAGE), 'offset': str(page * MY_CONSENTS_PAGE)}
            try:
                async with client.get(self.my_consents_url, headers=headers, params=params) as response:
                    if response.status != 200:
                        logger.warning(f'Could not look up the consent reference id of this Consent: OBP-API answered {response.status}')
                        return None
                    consents = (await response.json()).get('consents', [])
            except aiohttp.ClientError as error:
                logger.warning(f'Could not look up the consent reference id of this Consent: {error}')
                return None
            match = next((c for c in consents if c.get('consent_id') == self.token), None)
            if match:
                self.consent_reference_id = match.get('consent_reference_id')
                return self.consent_reference_id
            if len(consents) < MY_CONSENTS_PAGE:
                break
        logger.warning('Could not look up the consent reference id of this Consent: it is not among the person\'s own Consents')
        return None

    async def acheck_auth(self, token: str | None = None) -> bool:
        """
        Asynchronously verifies the authentication of a user by checking the validity of a consent JWT against the OBP API.
        This function makes a GET request to the current user endpoint with the consent JWT and consumer key in the headers.
        Args:
            token (str): The consentID received from the Open Banking Project API.
            Consent should be in the 'ACCEPTED' state.
        Returns:
            bool: True if the authentication check was successful (200 status code), False otherwise.
        Raises:
            No exceptions are explicitly raised, but network-related exceptions from the requests 
            library may occur during the API call.
        """
        if not token and not self.token:
            raise ValueError('Consent ID is required')
        
        if not token:
            token = self.token
        
        assert token is not None  # Type narrowing for type checker

        headers = await self.aconstruct_headers(token)

        # No part of the consent id is logged: it is a credential
        logger.debug(f"OBP consent validation - URL: {self.current_user_url}")

        client = await self.get_client()
        async with client.get(self.current_user_url, headers=headers) as response:
            if response.status == 200:
                response_data = await response.json()
                logger.info(f'OBP consent check successful: {response_data}')
                if token == self.token:
                    await self.find_consent_reference_id()
                logger.debug(f"OBP consent validation successful - Response headers: {dict(response.headers)}")
                logger.debug(f"OBP consent validation successful - Full response: {response_data}")
                return True
            else:
                error_text = await response.read()
                logger.error(f'Error checking OBP consent by consent ID: {error_text}')
                logger.debug(f"OBP consent validation failed - Status: {response.status}")
                logger.debug(f"OBP consent validation failed - Response headers: {dict(response.headers)}")
                logger.debug(f"OBP consent validation failed - Error details: {error_text}")
                return False
    
    def construct_headers(self, token: str | None = None) -> Dict[str, str]:
        
        if not token and not self.token:
            raise ValueError('Token is required')
        
        if not token:
            token = self.token
        
        assert token is not None  # Type narrowing for type checker
        
        consumer_key = os.getenv('OBP_CONSUMER_KEY')
        if not consumer_key:
            raise ValueError('OBP_CONSUMER_KEY not set in environment variables')

        headers = {
            'Consent-Id': token,
            'Consumer-Key': consumer_key,
        }

        # No part of the consent id or the Consumer-Key is logged
        logger.debug("OBPConsentAuth headers constructed")

        return headers

    async def aconstruct_headers(self, token: str | None = None) -> Dict[str, str]:
        """
        The consent headers with Opey's own client-credentials token, which proves to OBP-API that Opey, the app the
        Consent was given to, is the one presenting it. OBP-API needs this proof when its
        consumer_validation_method_for_consent is CLIENT_CREDENTIALS_TOKEN, and otherwise ignores the token here.
        Without OPEY_OIDC_TOKEN_URL, OPEY_OIDC_CLIENT_ID and OPEY_OIDC_CLIENT_SECRET the headers go without it.
        """
        headers = self.construct_headers(token)
        if service_token_provider.is_configured():
            service_token = await service_token_provider.get_token()
            if service_token:
                headers['Authorization'] = f'Bearer {service_token}'
        return headers
    
    async def get_current_user(self, token: str | None = None) -> Optional[dict]:
        """
        Asynchronously retrieves the current user ID associated with the provided consent token.
        
        Args:
            token (str): The consent ID token used for authentication.
        
        Returns:
            Optional[str]: The user ID if retrieval is successful, None otherwise.
        """
        if not token and not self.token:
            raise ValueError('Consent ID is required')
        
        if not token:
            token = self.token
        
        assert token is not None  # Type narrowing for type checker

        headers = await self.aconstruct_headers(token)

        client = await self.get_client()
        async with client.get(self.current_user_url, headers=headers) as response:
            if response.status == 200:
                response_data = await response.json()
                logger.info(f'Current user retrieved successfully: {response_data}')
                return response_data
            else:
                error_text = await response.read()
                logger.error(f'Error retrieving current user ID: {error_text}')
                return None

class OBPBearerAuth(BaseAuth):
    def __init__(self, bearer_token: str | None = None, *args, **kwargs):
        super().__init__(*args, **kwargs)

        self.base_uri = os.getenv('OBP_BASE_URL')
        if not self.base_uri:
            raise ValueError('OBP_BASE_URL not set in environment variables')

        self.token = bearer_token

        self.current_user_url = self.base_uri + CURRENT_USER_PATH

    def construct_headers(self, token: str | None = None) -> Dict[str, str]:
        if not token and not self.token:
            raise ValueError('Bearer token is required')

        if not token:
            token = self.token

        assert token is not None

        return {'Authorization': f'Bearer {token}'}

    async def acheck_auth(self, token: str | None = None) -> bool:
        if not token and not self.token:
            raise ValueError('Bearer token is required')

        if not token:
            token = self.token

        assert token is not None

        headers = await self.aconstruct_headers(token)

        masked_token = f"{token[:10]}...{token[-5:]}" if len(token) > 15 else token[:5] + "..."
        logger.debug(f"OBP bearer validation - URL: {self.current_user_url}")
        logger.debug(f"OBP bearer validation - Token (masked): {masked_token}")

        client = await self.get_client()
        async with client.get(self.current_user_url, headers=headers) as response:
            if response.status == 200:
                response_data = await response.json()
                logger.info(f'OBP bearer check successful: {response_data.get("user_id", "unknown")}')
                return True
            else:
                error_text = await response.read()
                logger.error(f'Error checking OBP bearer token: {error_text}')
                logger.debug(f"OBP bearer validation failed - Status: {response.status}")
                return False

    async def get_current_user(self, token: str | None = None) -> Optional[dict]:
        if not token and not self.token:
            raise ValueError('Bearer token is required')

        if not token:
            token = self.token

        assert token is not None

        headers = await self.aconstruct_headers(token)

        client = await self.get_client()
        async with client.get(self.current_user_url, headers=headers) as response:
            if response.status == 200:
                response_data = await response.json()
                logger.info(f'Current user retrieved successfully via bearer token: {response_data}')
                return response_data
            else:
                error_text = await response.read()
                logger.error(f'Error retrieving current user via bearer token: {error_text}')
                return None
