"""
Centralized Authentication, RBAC, and Webhook Signature Verification for AgentEcom.

Zero-dependency HS256 JWT signing/verification + constant-time API key / HMAC checks.
Fail-closed by default:
- Never trusts client-supplied X-User-Id headers.
- Rejects missing/invalid bearer tokens or API keys with HTTP 401.
- Enforces role-based access control (RBAC) for merchant/admin operations (HTTP 403).
- Fails closed on missing webhook secrets (HTTP 503) and invalid signatures (HTTP 401).
"""

import base64
import hashlib
import hmac
import json
import logging
import secrets
import time
from dataclasses import dataclass
from typing import Optional

from fastapi import Depends, Header, HTTPException, Request, status

from agentecom.config import settings

logger = logging.getLogger("agentecom.auth")


async def _emit_security_audit(
    event_type: str,
    actor: str,
    reason: str,
    user_id: Optional[str] = None,
    client_ip: Optional[str] = None,
) -> None:
    """Emit a non-blocking security audit event to Kafka (never includes raw tokens/secrets)."""
    from agentecom.core.kafka_producer import TOPIC_SECURITY_AUDIT, emit_telemetry_event

    await emit_telemetry_event(
        topic=TOPIC_SECURITY_AUDIT,
        partition_key=actor or client_ip or "anonymous",
        event_type=event_type,
        aggregate_id=actor or client_ip or "anonymous",
        payload={
            "user_id": user_id,
            "client_ip": client_ip,
            "reason": reason,
        },
    )

# Process-ephemeral fallback secret used ONLY in local dev/test when AUTH_SECRET_KEY is not configured.
# Production startup fails fast via validate_production_secrets().
_EPHEMERAL_SECRET = secrets.token_urlsafe(32)


def validate_production_secrets() -> None:
    """
    Fail fast on startup in production (or when REQUIRE_AUTH_SECRETS=true) if any
    required authentication/signing secret is missing.
    Prevents per-pod ephemeral JWT secrets from breaking multi-replica auth.
    """
    env = str(getattr(settings, "ENVIRONMENT", "development") or "development").lower()
    required = bool(getattr(settings, "REQUIRE_AUTH_SECRETS", False)) or env in ("production", "prod")
    if not required:
        return
    missing = [
        name
        for name in ("AUTH_SECRET_KEY", "MERCHANT_API_KEY", "WEBHOOK_SECRET", "MCP_API_KEY")
        if not getattr(settings, name, None)
    ]
    if missing:
        raise RuntimeError(
            f"Missing required production auth secrets ({', '.join(missing)}). "
            "Configure them via environment variables or set REQUIRE_AUTH_SECRETS=false for local dev."
        )


@dataclass(frozen=True)
class AuthPrincipal:
    """Verified caller identity derived strictly from server-verified credentials."""
    user_id: str
    role: str = "customer"  # "customer" | "merchant" | "admin" | "service"
    auth_method: str = "jwt"  # "jwt" | "api_key"

    @property
    def is_privileged(self) -> bool:
        return self.role in ("merchant", "admin")


def _get_signing_secret(override: Optional[str] = None) -> str:
    return override or settings.AUTH_SECRET_KEY or _EPHEMERAL_SECRET


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(data: str) -> bytes:
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + padding)


def _constant_time_match(provided: Optional[str], expected: Optional[str]) -> bool:
    if not provided or not expected:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


def create_access_token(
    user_id: str,
    role: str = "customer",
    expires_in_seconds: Optional[int] = None,
    secret: Optional[str] = None,
) -> str:
    """Issue a signed HS256 JWT access token for a user_id and role."""
    now = int(time.time())
    ttl = expires_in_seconds if expires_in_seconds is not None else settings.AUTH_TOKEN_TTL_SECONDS
    header = {"alg": "HS256", "typ": "JWT"}
    payload = {
        "sub": user_id,
        "role": role,
        "iat": now,
        "exp": now + ttl,
    }
    signing_key = _get_signing_secret(secret).encode("utf-8")
    header_b64 = _b64url_encode(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    payload_b64 = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    signature = hmac.new(signing_key, signing_input, hashlib.sha256).digest()
    return f"{header_b64}.{payload_b64}.{_b64url_encode(signature)}"


def verify_access_token(token: str, secret: Optional[str] = None) -> AuthPrincipal:
    """Verify an HS256 JWT token and return the authenticated principal."""
    parts = token.split(".")
    if len(parts) != 3:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication token format.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    header_b64, payload_b64, sig_b64 = parts
    try:
        header = json.loads(_b64url_decode(header_b64).decode("utf-8"))
        if header.get("alg") != "HS256":
            raise ValueError("Unsupported algorithm")
        signing_key = _get_signing_secret(secret).encode("utf-8")
        signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
        expected_sig = _b64url_encode(hmac.new(signing_key, signing_input, hashlib.sha256).digest())
        if not hmac.compare_digest(sig_b64, expected_sig):
            raise ValueError("Signature mismatch")

        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or tampered authentication token.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    exp = payload.get("exp")
    if not isinstance(exp, (int, float)) or time.time() >= exp:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication token has expired.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    user_id = payload.get("sub")
    if not user_id or not isinstance(user_id, str):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication token missing subject claim.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    role = payload.get("role", "customer")
    if role not in ("customer", "merchant", "admin", "service"):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid role claim in authentication token.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    return AuthPrincipal(user_id=user_id, role=role, auth_method="jwt")


def _extract_bearer_token(authorization: Optional[str]) -> Optional[str]:
    if not authorization:
        return None
    parts = authorization.strip().split(" ", 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1].strip() or None
    return None


def _authenticate_credentials(
    authorization: Optional[str],
    x_api_key: Optional[str],
    allow_mcp_key: bool = False,
) -> Optional[AuthPrincipal]:
    """Resolve verified credentials from Authorization: Bearer or X-API-Key."""
    bearer = _extract_bearer_token(authorization)
    api_key = x_api_key.strip() if x_api_key else None

    # 1. Check merchant API key (grants merchant role)
    merchant_key = settings.MERCHANT_API_KEY
    if merchant_key:
        if _constant_time_match(api_key, merchant_key) or _constant_time_match(bearer, merchant_key):
            return AuthPrincipal(user_id="merchant_admin", role="merchant", auth_method="api_key")

    # 2. Check MCP service API key if permitted on the route
    if allow_mcp_key:
        mcp_key = settings.MCP_API_KEY
        if mcp_key:
            if _constant_time_match(api_key, mcp_key) or _constant_time_match(bearer, mcp_key):
                return AuthPrincipal(user_id="mcp_service", role="service", auth_method="api_key")

    # 3. Verify HS256 JWT bearer token
    if bearer:
        return verify_access_token(bearer)

    # 4. If an X-API-Key was supplied but matched nothing, reject explicitly
    if api_key:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid API key.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    return None


async def get_current_user(
    request: Request,
    authorization: Optional[str] = Header(None, alias="Authorization"),
    x_api_key: Optional[str] = Header(None, alias="X-API-Key"),
) -> AuthPrincipal:
    """Require an authenticated user (JWT Bearer token or valid MERCHANT_API_KEY)."""
    client_ip = request.client.host if request.client else "unknown"
    try:
        principal = _authenticate_credentials(authorization, x_api_key, allow_mcp_key=False)
    except HTTPException as exc:
        await _emit_security_audit(
            "security.auth_failed",
            actor=client_ip,
            reason=str(exc.detail),
            client_ip=client_ip,
        )
        raise
    if principal is None:
        await _emit_security_audit(
            "security.auth_failed",
            actor=client_ip,
            reason="Missing authentication credentials.",
            client_ip=client_ip,
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return principal


async def get_optional_user(
    authorization: Optional[str] = Header(None, alias="Authorization"),
    x_api_key: Optional[str] = Header(None, alias="X-API-Key"),
) -> Optional[AuthPrincipal]:
    """
    Return verified AuthPrincipal if credentials are provided, else None.
    Invalid/tampered credentials still raise 401.
    """
    return _authenticate_credentials(authorization, x_api_key, allow_mcp_key=False)


async def require_merchant(
    request: Request,
    principal: AuthPrincipal = Depends(get_current_user),
) -> AuthPrincipal:
    """Require merchant or admin role (RBAC)."""
    if not principal.is_privileged:
        client_ip = request.client.host if request.client else "unknown"
        await _emit_security_audit(
            "security.rbac_denied",
            actor=principal.user_id,
            reason="Merchant or admin privileges required.",
            user_id=principal.user_id,
            client_ip=client_ip,
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Merchant or admin privileges required.",
        )
    return principal


async def require_mcp_auth(
    request: Request,
    authorization: Optional[str] = Header(None, alias="Authorization"),
    x_api_key: Optional[str] = Header(None, alias="X-API-Key"),
) -> AuthPrincipal:
    """
    Require authentication for MCP endpoints.
    Accepts MCP_API_KEY, MERCHANT_API_KEY, or a valid HS256 JWT bearer token.
    """
    client_ip = request.client.host if request.client else "unknown"
    try:
        principal = _authenticate_credentials(authorization, x_api_key, allow_mcp_key=True)
    except HTTPException as exc:
        await _emit_security_audit(
            "security.mcp_auth_failed",
            actor=client_ip,
            reason=str(exc.detail),
            client_ip=client_ip,
        )
        raise
    if principal is None:
        await _emit_security_audit(
            "security.mcp_auth_failed",
            actor=client_ip,
            reason="MCP authentication required.",
            client_ip=client_ip,
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="MCP authentication required.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return principal


def verify_hmac_signature(raw_body: bytes, signature_header: str, secret: str) -> bool:
    """
    Verify HMAC-SHA256 signature of raw_body against hex (optionally 'sha256=' prefixed)
    or base64-encoded signature header.
    """
    if not signature_header or not secret:
        return False
    cleaned = signature_header.strip()
    digest = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).digest()
    expected_hex = digest.hex()
    expected_b64 = base64.b64encode(digest).decode("utf-8")

    hex_candidate = cleaned[7:] if cleaned.lower().startswith("sha256=") else cleaned
    return (
        hmac.compare_digest(hex_candidate.lower(), expected_hex)
        or hmac.compare_digest(cleaned, expected_b64)
    )


async def require_webhook_auth(
    request: Request,
    x_webhook_secret: Optional[str] = Header(None, alias="X-Webhook-Secret"),
    x_webhook_signature: Optional[str] = Header(None, alias="X-Webhook-Signature"),
) -> bytes:
    """
    Fail-closed authentication for internal merchant webhooks.
    Requires WEBHOOK_SECRET to be configured and matched via either
    X-Webhook-Secret or X-Webhook-Signature (HMAC-SHA256 of raw body).
    """
    secret = settings.WEBHOOK_SECRET
    if not secret:
        logger.error("Rejected webhook request: WEBHOOK_SECRET is not configured.")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Webhook authentication secret is not configured.",
        )

    raw_body = await request.body()
    if _constant_time_match(x_webhook_secret, secret):
        return raw_body
    if x_webhook_signature and verify_hmac_signature(raw_body, x_webhook_signature, secret):
        return raw_body

    logger.warning("Rejected webhook request with missing or invalid credentials.")
    client_ip = request.client.host if request.client else "unknown"
    await _emit_security_audit(
        "security.webhook_auth_failed",
        actor=client_ip,
        reason="Invalid or missing webhook authentication.",
        client_ip=client_ip,
    )
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid or missing webhook authentication.",
    )


async def require_webhook_or_merchant(
    request: Request,
    x_webhook_secret: Optional[str] = Header(None, alias="X-Webhook-Secret"),
    x_webhook_signature: Optional[str] = Header(None, alias="X-Webhook-Signature"),
    authorization: Optional[str] = Header(None, alias="Authorization"),
    x_api_key: Optional[str] = Header(None, alias="X-API-Key"),
) -> None:
    """Allow either a valid WEBHOOK_SECRET/HMAC signature or merchant/admin credentials."""
    secret = settings.WEBHOOK_SECRET
    if secret:
        if _constant_time_match(x_webhook_secret, secret):
            return
        if x_webhook_signature:
            raw_body = await request.body()
            if verify_hmac_signature(raw_body, x_webhook_signature, secret):
                return

    client_ip = request.client.host if request.client else "unknown"
    try:
        principal = _authenticate_credentials(authorization, x_api_key, allow_mcp_key=False)
    except HTTPException as exc:
        await _emit_security_audit(
            "security.webhook_auth_failed",
            actor=client_ip,
            reason=str(exc.detail),
            client_ip=client_ip,
        )
        raise
    if principal is not None:
        if principal.is_privileged:
            return
        await _emit_security_audit(
            "security.rbac_denied",
            actor=principal.user_id,
            reason="Merchant or admin privileges required.",
            user_id=principal.user_id,
            client_ip=client_ip,
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Merchant or admin privileges required.",
        )

    await _emit_security_audit(
        "security.webhook_auth_failed",
        actor=client_ip,
        reason="Webhook secret or merchant authentication required.",
        client_ip=client_ip,
    )
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Webhook secret or merchant authentication required.",
    )
