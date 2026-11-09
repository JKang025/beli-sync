"""Getting an authenticated client with no human in the loop, if possible.

Decision order, cheapest and least intrusive first:

    1. stored tokens  -> refresh the access token        (one request)
    2. refresh token dead (7-day lifetime) or missing
                      -> log in with the keychain password (one request)
    3. no saved password, or it was rejected
                      -> AuthRequiredError: only the user can fix this

Tokens are persisted after every successful step, so the expensive,
rate-limited login is never repeated just because a later call failed.
"""

from __future__ import annotations

from .auth import PasswordCredentials, TokenPair, read_tokens, write_tokens
from .client import BeliClient
from .credentials import load_credentials
from .errors import AuthRequiredError, BeliAuthError
from .paths import StatePaths
from .transport import ThrottledTransport


def open_session(transport: ThrottledTransport, paths: StatePaths) -> BeliClient:
    """Return a client holding a freshly validated access token."""
    stored: TokenPair | None = read_tokens(paths.tokens)
    if stored is not None:
        client = BeliClient(transport, tokens=stored)
        try:
            client.refresh()
            write_tokens(paths.tokens, client.tokens)
            return client
        except BeliAuthError:
            pass  # refresh token expired or revoked; fall through to the password

    credentials: PasswordCredentials | None = load_credentials(paths)
    if credentials is None:
        raise AuthRequiredError("No saved Beli login. Run `beli auth login` once.")

    fresh_client = BeliClient(transport)
    try:
        fresh_client.login(credentials)
    except BeliAuthError as exc:
        raise AuthRequiredError(
            f"The saved Beli password was rejected ({exc}). Run `beli auth login` again."
        ) from exc
    write_tokens(paths.tokens, fresh_client.tokens)
    return fresh_client
