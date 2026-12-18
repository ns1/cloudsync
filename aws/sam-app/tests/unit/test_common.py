"""Tests for shared_layer/common.py — token handling."""
import sys
import os
import json
import time
import jwt
import pytest
from unittest.mock import patch
from requests import Response

# shared_layer is a Lambda layer — add it to path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '../../src/shared_layer'))

from common import dns_post, get_tokens_using_api_key, insert_token
import constants


def make_response(status_code, text='{"data": {"access_token": "at", "refresh_token": "rt"}}'):
    res = Response()
    res.status_code = status_code
    res._content = text.encode()
    return res


class MockSecretHandler:
    def __init__(self, ns1_key=None, cs_key=None):
        self._secrets = {}
        if ns1_key:
            self._secrets['CloudSync/NS1APIKey'] = ns1_key
        if cs_key:
            self._secrets['CloudSync/CloudSyncAPIKey'] = cs_key

    def get_if_present(self, name):
        return self._secrets.get(name)

    def upsert(self, name, value):
        self._secrets[name] = value


class TestGetTokensUsingApiKey:
    def test_success_returns_response(self):
        secret_handler = MockSecretHandler(ns1_key='valid-key')
        with patch('common.requests.post', return_value=make_response(200)) as mock_post:
            res = get_tokens_using_api_key('https://endpoint/token', secret_handler)
            assert res.status_code == 200
            mock_post.assert_called_once()

    def test_401_raises_exception(self):
        """4xx raises a plain Exception so SQS retries and eventually routes to DLQ."""
        secret_handler = MockSecretHandler(ns1_key='expired-key')
        with patch('common.requests.post', return_value=make_response(401, '{"error":"user unauthorized"}')):
            with pytest.raises(Exception) as exc:
                get_tokens_using_api_key('https://endpoint/token', secret_handler)
            assert '401' in str(exc.value)

    def test_403_raises_exception(self):
        secret_handler = MockSecretHandler(ns1_key='bad-key')
        with patch('common.requests.post', return_value=make_response(403, '{"error":"forbidden"}')):
            with pytest.raises(Exception):
                get_tokens_using_api_key('https://endpoint/token', secret_handler)

    def test_500_raises_exception(self):
        secret_handler = MockSecretHandler(ns1_key='valid-key')
        with patch('common.requests.post', return_value=make_response(500, 'internal error')):
            with pytest.raises(Exception) as exc:
                get_tokens_using_api_key('https://endpoint/token', secret_handler)
            assert '500' in str(exc.value)

    def test_no_api_key_raises_exception(self):
        secret_handler = MockSecretHandler()
        with pytest.raises(Exception, match='API keys are not set'):
            get_tokens_using_api_key('https://endpoint/token', secret_handler)


class TestInsertToken:
    """Tests for the insert_token decorator — specifically the 4xx fast-path on refresh."""

    def _make_handler(self):
        """Returns a dns_post-like function wrapped with insert_token."""
        import constants

        @insert_token
        def fake_post(endpoint, msg, headers):
            r = Response()
            r.status_code = 202
            r._content = b''
            return r

        return fake_post

    def test_refresh_token_401_falls_through_to_api_key(self):
        """4xx on the refresh token path falls through to the API key path.
        The API key in Secrets Manager may still be valid (e.g. key rotation)."""
        import constants
        secret_handler = MockSecretHandler(ns1_key='valid-key')
        secret_handler.upsert(constants.ACCESS_TOKEN_NAME, None)
        secret_handler.upsert(constants.REFRESH_TOKEN_NAME, 'old-refresh-token')

        fake_post = self._make_handler()

        responses = [
            make_response(401, '{"error":"user unauthorized"}'),  # refresh token → 401
            make_response(200),                                    # api key → 200
        ]
        with patch('common.requests.post', side_effect=responses):
            # Should succeed — fell through to API key path
            result = fake_post('https://endpoint', {}, secret_handler)
            assert result.status_code == 202

    def test_refresh_token_401_and_api_key_also_fails_raises_exception(self):
        """4xx on refresh token falls through to API key; if that also fails, raises Exception → DLQ."""
        import constants
        secret_handler = MockSecretHandler(ns1_key='expired-key')
        secret_handler.upsert(constants.ACCESS_TOKEN_NAME, None)
        secret_handler.upsert(constants.REFRESH_TOKEN_NAME, 'old-refresh-token')

        fake_post = self._make_handler()

        responses = [
            make_response(401, '{"error":"user unauthorized"}'),  # refresh token → 401
            make_response(401, '{"error":"user unauthorized"}'),  # api key → 401
        ]
        with patch('common.requests.post', side_effect=responses):
            with pytest.raises(Exception):
                fake_post('https://endpoint', {}, secret_handler)

    def test_refresh_token_500_falls_through_to_api_key(self):
        """5xx on the refresh token path falls through to the API key path (tokens=None path)."""
        import constants
        secret_handler = MockSecretHandler(ns1_key='valid-key')
        secret_handler.upsert(constants.ACCESS_TOKEN_NAME, None)
        secret_handler.upsert(constants.REFRESH_TOKEN_NAME, 'old-refresh-token')

        fake_post = self._make_handler()

        responses = [
            make_response(500, 'error'),            # refresh token → 500
            make_response(200),                     # api key → 200
        ]
        with patch('common.requests.post', side_effect=responses):
            # Should succeed — fell through to API key path
            result = fake_post('https://endpoint', {}, secret_handler)
            assert result.status_code == 202


def cached_access_token(**claims):
    return jwt.encode(
        {'exp': time.time() + 600, **claims},
        'fixture-signing-key-long-enough-for-hs256',
        algorithm='HS256',
    )


@pytest.mark.parametrize('final_status', [202, 401])
def test_access_401_renews_with_refresh_and_retries_only_once(final_status):
    secrets = MockSecretHandler(ns1_key='valid-api-key')
    old_access = cached_access_token()
    secrets.upsert(constants.ACCESS_TOKEN_NAME, old_access)
    secrets.upsert(constants.REFRESH_TOKEN_NAME, 'old-refresh')
    message = {'msg_type': 'update', 'payload': {'records': []}}
    with patch('common.requests.post', side_effect=[
        make_response(401), make_response(200), make_response(final_status),
    ]) as post:
        response = dns_post('https://endpoint', message, secrets)
    assert response.status_code == final_status
    assert [call.args[0] for call in post.call_args_list] == [
        'https://endpoint/dns', 'https://endpoint/token', 'https://endpoint/dns',
    ]
    first, renewal, retry = [call.kwargs for call in post.call_args_list]
    assert first['headers']['Authorization'] == f'Bearer {old_access}'
    assert renewal['headers'] == {'Authorization': 'Bearer old-refresh'}
    assert retry['headers']['Authorization'] == 'Bearer at'
    assert first['data'] == retry['data'] == json.dumps(message)
    assert secrets.get_if_present(constants.ACCESS_TOKEN_NAME) == 'at'
    assert secrets.get_if_present(constants.REFRESH_TOKEN_NAME) == 'rt'


@pytest.mark.parametrize('key_option, header', [
    ('ns1_key', 'x-nsone-key'), ('cs_key', 'x-cloudsync-key'),
])
def test_access_and_refresh_401_fall_back_to_api_key(key_option, header):
    secrets = MockSecretHandler(**{key_option: 'valid-key'})
    secrets.upsert(constants.ACCESS_TOKEN_NAME, cached_access_token())
    secrets.upsert(constants.REFRESH_TOKEN_NAME, 'old-refresh')
    with patch('common.requests.post', side_effect=[
        make_response(401), make_response(401), make_response(200), make_response(202),
    ]) as post:
        response = dns_post('https://endpoint', {}, secrets)
    assert response.status_code == 202
    assert [call.args[0] for call in post.call_args_list] == [
        'https://endpoint/dns', 'https://endpoint/token',
        'https://endpoint/token', 'https://endpoint/dns',
    ]
    assert post.call_args_list[2].kwargs['headers'] == {header: 'valid-key'}
    assert secrets.get_if_present(constants.ACCESS_TOKEN_NAME) == 'at'
    assert secrets.get_if_present(constants.REFRESH_TOKEN_NAME) == 'rt'


def test_access_refresh_and_api_key_401_propagate_without_dns_retry():
    secrets = MockSecretHandler(ns1_key='invalid-key')
    secrets.upsert(constants.ACCESS_TOKEN_NAME, cached_access_token())
    secrets.upsert(constants.REFRESH_TOKEN_NAME, 'old-refresh')
    with patch('common.requests.post', side_effect=[make_response(401)] * 3) as post:
        with pytest.raises(Exception, match='Token request failed'):
            dns_post('https://endpoint', {}, secrets)
    assert [call.args[0] for call in post.call_args_list] == [
        'https://endpoint/dns', 'https://endpoint/token', 'https://endpoint/token',
    ]


@pytest.mark.parametrize('status', [202, 403, 500])
def test_non_401_dns_response_does_not_renew_or_retry(status):
    secrets = MockSecretHandler(ns1_key='valid-key')
    secrets.upsert(constants.ACCESS_TOKEN_NAME, cached_access_token())
    with patch('common.requests.post', return_value=make_response(status)) as post:
        response = dns_post('https://endpoint', {}, secrets)
    assert response.status_code == status
    post.assert_called_once()
    assert post.call_args.args[0] == 'https://endpoint/dns'


@pytest.mark.parametrize('access_token', [
    'malformed-token', cached_access_token(exp=None),
    cached_access_token(exp=time.time() - 60), cached_access_token(exp=time.time() + 10),
])
def test_unusable_cached_access_token_renews_before_dns_request(access_token):
    secrets = MockSecretHandler(ns1_key='valid-key')
    secrets.upsert(constants.ACCESS_TOKEN_NAME, access_token)
    secrets.upsert(constants.REFRESH_TOKEN_NAME, 'old-refresh')
    with patch('common.requests.post', side_effect=[make_response(200), make_response(202)]) as post:
        response = dns_post('https://endpoint', {}, secrets)
    assert response.status_code == 202
    assert [call.args[0] for call in post.call_args_list] == [
        'https://endpoint/token', 'https://endpoint/dns',
    ]


@pytest.mark.parametrize('invalid_pair', [
    {'data': None}, {'data': {'access_token': 'partial-token'}},
    {'data': {'access_token': '', 'refresh_token': 'refresh'}},
])
def test_invalid_refresh_response_falls_back_to_api_key(invalid_pair):
    secrets = MockSecretHandler(ns1_key='valid-key')
    secrets.upsert(constants.REFRESH_TOKEN_NAME, 'old-refresh')
    with patch('common.requests.post', side_effect=[
        make_response(200, json.dumps(invalid_pair)), make_response(200), make_response(202),
    ]) as post:
        response = dns_post('https://endpoint', {}, secrets)
    assert response.status_code == 202
    assert post.call_args_list[1].kwargs['headers'] == {'x-nsone-key': 'valid-key'}


def test_invalid_api_key_response_does_not_persist_partial_tokens():
    secrets = MockSecretHandler(ns1_key='valid-key')
    with patch('common.requests.post', return_value=make_response(
        200, '{"data":{"access_token":"partial-token"}}',
    )) as post:
        with pytest.raises(Exception, match='Expected a nonempty access/refresh token pair'):
            dns_post('https://endpoint', {}, secrets)
    post.assert_called_once()
    assert secrets.get_if_present(constants.ACCESS_TOKEN_NAME) is None
    assert secrets.get_if_present(constants.REFRESH_TOKEN_NAME) is None
