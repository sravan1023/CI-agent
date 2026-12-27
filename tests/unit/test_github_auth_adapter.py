import json
import time

import httpx
import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from ci_agent.integrations.github.client import GitHubClient
from ci_agent.integrations.github.models import RunKey


def test_app_token_request_uses_a_signed_assertion_and_repository_scope():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    run = RunKey(repository_id=12, installation_id=23, workflow_id=34, run_id=45, attempt=1)
    calls = []

    def transport(request):
        calls.append(request.url.path)
        assert request.method == "POST"
        assertion = request.headers["Authorization"].removeprefix("Bearer ")
        now = time.time()
        claims = jwt.decode(assertion, key.public_key(), algorithms=["RS256"], issuer="7")
        assert now - 45 < claims["iat"] <= now < claims["exp"] < now + 360
        assert json.loads(request.content) == {
            "repository_ids": [12], "permissions": {"actions": "read", "pull_requests": "read"},
        }
        return httpx.Response(201, json={"token": "synthetic-installation", "expires_at": "2099-01-01T00:00:00Z"})

    client = GitHubClient(7, pem, transport=httpx.MockTransport(transport))
    try:
        assert client._token(run, False) == client._token(run, False) == "synthetic-installation"
    finally:
        client.close()
    assert calls == ["/app/installations/23/access_tokens"]
