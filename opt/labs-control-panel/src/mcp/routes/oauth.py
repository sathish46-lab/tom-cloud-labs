"""OAuth 2.1 + PKCE implementation and HTTP routes (metadata, registration, authorize, token, jwks)."""
import base64
import hashlib
import secrets
from datetime import datetime, timedelta
from typing import List, Optional
from urllib.parse import urlencode

from mcp.server.fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse

from src.mcp.db import get_db
from src.mcp.routes.util import escape_html
from src.mcp.settings import (
    MCP_PUBLIC_URL,
    OAUTH_ACCESS_TOKEN_TTL,
    OAUTH_AUTH_CODE_TTL,
    OAUTH_REFRESH_TOKEN_TTL,
    PKCE_CODE_VERIFIER_MAX_LEN,
)


def generate_code_verifier() -> str:
    """Generate PKCE code verifier (43-128 chars)."""
    return secrets.token_urlsafe(32)[:PKCE_CODE_VERIFIER_MAX_LEN]

def generate_code_challenge(verifier: str) -> str:
    """Generate PKCE code challenge (S256)."""
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).decode().rstrip('=')

def verify_pkce(verifier: str, challenge: str) -> bool:
    """Verify PKCE code verifier against challenge."""
    return generate_code_challenge(verifier) == challenge

def generate_token() -> str:
    """Generate secure random token."""
    return secrets.token_urlsafe(32)

def get_base_url(request: Request) -> str:
    """Get base URL from request."""
    return f"{request.url.scheme}://{request.url.netloc}"

async def get_oauth_client(db, client_id: str) -> Optional[dict]:
    """Get OAuth client by ID."""
    return db.mcp_clients.find_one({"client_id": client_id})

async def create_oauth_client(db, client_name: str, redirect_uris: List[str], scopes: List[str] = None) -> dict:
    """Create new OAuth client (dynamic registration)."""
    client_id = f"mcp_{secrets.token_urlsafe(16)}"
    client_secret = secrets.token_urlsafe(32)
    
    client_doc = {
        "client_id": client_id,
        "client_secret": client_secret,
        "client_name": client_name,
        "redirect_uris": redirect_uris,
        "scopes": scopes or ["openid", "profile", "email"],
        "created_at": datetime.utcnow(),
        "updated_at": datetime.utcnow()
    }
    
    db.mcp_clients.insert_one(client_doc)
    return client_doc

async def store_auth_code(db, code: str, client_id: str, user_id: str, redirect_uri: str, 
                          scopes: List[str], code_challenge: str, code_challenge_method: str) -> None:
    """Store authorization code."""
    expires_at = datetime.utcnow() + timedelta(seconds=OAUTH_AUTH_CODE_TTL)
    
    db.mcp_oauth_auth_codes.insert_one({
        "code": code,
        "client_id": client_id,
        "user_id": user_id,
        "redirect_uri": redirect_uri,
        "scopes": scopes,
        "code_challenge": code_challenge,
        "code_challenge_method": code_challenge_method,
        "created_at": datetime.utcnow(),
        "expires_at": expires_at
    })

async def get_and_delete_auth_code(db, code: str) -> Optional[dict]:
    """Get and delete authorization code (single use)."""
    doc = db.mcp_oauth_auth_codes.find_one_and_delete({
        "code": code,
        "expires_at": {"$gt": datetime.utcnow()}
    })
    return doc

async def store_tokens(db, client_id: str, user_id: str, scopes: List[str]) -> dict:
    """Store access and refresh tokens."""
    access_token = f"mcp_{generate_token()}"
    refresh_token = f"mcp_rt_{generate_token()}"
    
    access_hash = hashlib.sha256(access_token.encode()).hexdigest()
    refresh_hash = hashlib.sha256(refresh_token.encode()).hexdigest()
    
    access_expires = datetime.utcnow() + timedelta(seconds=OAUTH_ACCESS_TOKEN_TTL)
    refresh_expires = datetime.utcnow() + timedelta(seconds=OAUTH_REFRESH_TOKEN_TTL)
    
    import bcrypt
    access_enc = bcrypt.hashpw(access_token.encode(), bcrypt.gensalt(12))
    refresh_enc = bcrypt.hashpw(refresh_token.encode(), bcrypt.gensalt(12))
    
    # Store in mcp_tokens (compatible with existing Bearer token auth)
    db.mcp_tokens.insert_one({
        "user_id": user_id,
        "client_id": client_id,
        "access_token_hash": access_hash,
        "access_token_enc": access_enc.decode(),
        "access_expires_at": access_expires,
        "refresh_token_hash": refresh_hash,
        "refresh_token_enc": refresh_enc.decode(),
        "refresh_expires_at": refresh_expires,
        "scopes": scopes,
        "created_at": datetime.utcnow(),
        "revoked": False
    })
    
    return {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "expires_in": OAUTH_ACCESS_TOKEN_TTL,
        "token_type": "Bearer",
        "scope": " ".join(scopes)
    }

async def validate_refresh_token(db, refresh_token: str, client_id: str) -> Optional[dict]:
    """Validate and rotate refresh token."""
    refresh_hash = hashlib.sha256(refresh_token.encode()).hexdigest()
    
    import bcrypt
    doc = db.mcp_tokens.find_one({
        "refresh_token_hash": refresh_hash,
        "client_id": client_id,
        "refresh_expires_at": {"$gt": datetime.utcnow()},
        "revoked": {"$ne": True}
    })
    
    if not doc:
        return None
    
    if not bcrypt.checkpw(refresh_token.encode(), doc["refresh_token_enc"].encode()):
        return None
    
    # Revoke old tokens
    db.mcp_tokens.update_one(
        {"_id": doc["_id"]},
        {"$set": {"revoked": True}}
    )
    
    return {
        "user_id": doc["user_id"],
        "scopes": doc.get("scopes", ["labs:*"])
    }

def setup_oauth_routes(mcp: FastMCP):
    """Setup OAuth routes.

    PHP (Apache) is the only login server. The Python MCP server keeps only:
      - /mcp/jwks          (SDK fetches it to verify tokens)
      - /.well-known/oauth-protected-resource  (RFC 9728 resource metadata)

    Removed: authorization-server metadata, dynamic registration, authorize,
    consent, and token endpoints — all now served by PHP under Apache.
    """

    @mcp.custom_route("/.well-known/oauth-protected-resource", methods=["GET"])
    async def protected_resource_metadata(request: Request):
        """OAuth 2.0 Protected Resource Metadata (RFC 9728)."""
        base = MCP_PUBLIC_URL
        return JSONResponse({
            "resource": f"{base}/mcp",
            "authorization_servers": [base],
            "scopes_supported": ["openid", "profile", "email"],
            "bearer_methods_supported": ["header"]
        })

    @mcp.custom_route("/mcp/jwks", methods=["GET"])
    async def jwks(request: Request):
        """JWKS endpoint for token verification."""
        return JSONResponse({"keys": []})
