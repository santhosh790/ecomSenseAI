import os
import secrets

from fastapi import Header, HTTPException

ANONYMOUS_CALLER = "anonymous"


def _configured_tokens() -> dict[str, str]:
    # ECOMSENSE_API_TOKENS="phone-app=<token>,ops=<token>"
    tokens = {}
    for entry in os.getenv("ECOMSENSE_API_TOKENS", "").split(","):
        name, separator, token = entry.strip().partition("=")
        if separator and name.strip() and token.strip():
            tokens[name.strip()] = token.strip()
    return tokens


def authenticated_caller(authorization: str | None = Header(default=None)) -> str:
    """Return the caller name for a valid bearer token; open access when no tokens are configured."""
    tokens = _configured_tokens()
    if not tokens:
        return ANONYMOUS_CALLER

    scheme, _, presented = (authorization or "").partition(" ")
    if scheme.lower() == "bearer" and presented.strip():
        presented_bytes = presented.strip().encode()
        for name, expected in tokens.items():
            if secrets.compare_digest(presented_bytes, expected.encode()):
                return name
    raise HTTPException(
        status_code=401,
        detail="Invalid or missing credentials.",
        headers={"WWW-Authenticate": "Bearer"},
    )
