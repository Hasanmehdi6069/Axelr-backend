# api/auth.py
"""
AXELR Auth Layer
================
Single source of truth for identity:
  * ``get_current_user``  — FastAPI dependency used by ~40 routes
  * JWT issue / verify    — internal tokens (GitHub, email)
  * Google ID-token verify
  * GitHub OAuth flow
  * Email + password
  * WebAuthn (optional, guarded)
  * ``_create_user_from_google`` / ``_reset_quotas_if_needed``

No route here mutates billing; that's in ``routes_billing``.
"""

from __future__ import annotations

import contextlib
import logging
import secrets
import urllib.parse
from datetime import datetime, timedelta, timezone
from typing import Any

import bcrypt
import jwt
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from google.auth.transport import requests as google_requests
from google.oauth2 import id_token
from jwt import InvalidTokenError as JWTError
from pydantic import BaseModel, EmailStr

from .config import (
    ACCESS_TOKEN_EXPIRE_MINUTES,
    ADMIN_EMAIL,
    ALGORITHM,
    GITHUB_CLIENT_ID,
    GITHUB_CLIENT_SECRET,
    GITHUB_REDIRECT_URI,
    GOOGLE_CLIENT_ID,
    JWT_SECRETS,
    ORIGIN,
    RP_ID,
    RP_NAME,
    SECRET_KEY,
    get_http_client,
)
from .state import (
    delete_redis_cache,
    get_redis_cache,
    set_redis_cache,
    state,
)

logger = logging.getLogger("axelr.auth")
security = HTTPBearer()
router = APIRouter(tags=["auth"])


# ── Password helpers ─────────────────────────────────────────────────────────


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()


def verify_password(password: str, hashed: str) -> bool:
    try:
        return bcrypt.checkpw(password.encode(), hashed.encode())
    except Exception:
        return False


# ── JWT helpers ──────────────────────────────────────────────────────────────


def create_access_token(data: dict) -> str:
    to_encode = data.copy()
    to_encode["exp"] = datetime.now(timezone.utc) + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)


def decode_token(token: str) -> dict | None:
    for secret in JWT_SECRETS:
        try:
            return jwt.decode(token, secret, algorithms=[ALGORITHM])
        except JWTError:
            continue
    return None


# ── User provisioning ────────────────────────────────────────────────────────


def _empty_ai_quotas() -> dict[str, int]:
    """Daily per-provider counters, zero-initialised."""
    keys = (
        "dailyCloudflareQuota",
        "dailyGeminiQuota",
        "dailyOpenRouterQuota",
        "dailyGroqQuota",
        "dailyHuggingFaceQuota",
        "dailyMistralQuota",
        "dailyGithubQuota",
        "dailyNrouterQuota",
        "dailyTextCortexQuota",
        "dailyModelscopeQuota",
        "dailyOllamaQuota",
        "dailyNaraQuota",
        "dailyOvhcloudQuota",
        "dailySiliconflowQuota",
        "dailyAgnesQuota",
        "dailyBazaarlinkQuota",
        "dailyRequestyQuota",
        "dailyManifestQuota",
        "dailyZhipuQuota",
        "dailyTeamorouterQuota",
    )
    return {k: 0 for k in keys}


def _new_user_doc(*, is_admin: bool, **identity: Any) -> dict:
    """Canonical user document. Used by every provisioning path."""
    now = datetime.now(timezone.utc)
    doc: dict[str, Any] = {
        **identity,
        "tier": "free",
        "dailyUsage": 0,
        "dailyUiUxUsage": 0,
        "storageBytesUsed": 0,
        "lastUsageDate": now,
        "customInstructions": "",
        "subTierOptions": {"hasDataAccess": False, "hasDesignAccess": False},
        "quotas": {
            "dailyExtractionsUsed": 0,
            "dailyGenerationsUsed": 0,
            "dailyEnhancementsUsed": 0,
            "monthlyEnhancementsLimit": 3,
            "lastQuotaReset": now,
        },
        "tokenUsage": {
            "totalPromptTokens": 0,
            "totalCompletionTokens": 0,
            "dailyPromptTokens": 0,
            "dailyCompletionTokens": 0,
            "lastTokenReset": now,
        },
        "isAdmin": is_admin,
        **_empty_ai_quotas(),
        "lastAiQuotaReset": now,
        "puter_enabled": False,
        "preferences": {"defaultWorkspace": "data"},
    }
    return doc


async def _create_user_from_google(idinfo: dict) -> dict:
    new_user = _new_user_doc(
        is_admin=idinfo["email"] == ADMIN_EMAIL,
        googleId=idinfo["sub"],
        email=idinfo["email"],
        displayName=idinfo.get("name", idinfo["email"]),
    )
    result = await state.users_col.insert_one(new_user)
    user_doc = await state.users_col.find_one({"_id": result.inserted_id})
    logger.info("user_created_google email=%s", idinfo["email"])
    return user_doc


async def _reset_quotas_if_needed(user_doc: dict) -> dict:
    """
    Auth-path quota refresh. Redis-only, never writes Mongo.

    Invariant (CTO directive #3): zero DB writes on the auth path.
    The background sync worker in api/quota.py is the ONLY writer
    of quota state to Mongo.
    """
    if state.redis_client is None:
        return user_doc

    now = datetime.now(timezone.utc)
    today = datetime(now.year, now.month, now.day, tzinfo=timezone.utc)
    last_reset = user_doc.get("quotas", {}).get("lastQuotaReset")
    if not (last_reset and isinstance(last_reset, datetime)):
        return user_doc

    if last_reset.tzinfo is None:
        last_reset = last_reset.replace(tzinfo=timezone.utc)
    last_reset_day = datetime(
        last_reset.year,
        last_reset.month,
        last_reset.day,
        tzinfo=timezone.utc,
    )
    if today <= last_reset_day:
        return user_doc

    uid = str(user_doc["_id"])
    fields = (
        "dailyUsage",
        "dailyUiUxUsage",
        "quotas.dailyExtractionsUsed",
        "quotas.dailyGenerationsUsed",
        "quotas.dailyEnhancementsUsed",
        "tokenUsage.dailyPromptTokens",
        "tokenUsage.dailyCompletionTokens",
        "dailyCloudflareQuota",
        "dailyGeminiQuota",
        "dailyOpenRouterQuota",
        "dailyGroqQuota",
        "dailyHuggingFaceQuota",
        "dailyMistralQuota",
        "dailyGithubQuota",
        "dailyNrouterQuota",
        "dailyTextCortexQuota",
        "dailyModelscopeQuota",
        "dailyOllamaQuota",
        "dailyNaraQuota",
        "dailyOvhcloudQuota",
        "dailySiliconflowQuota",
        "dailyAgnesQuota",
        "dailyBazaarlinkQuota",
        "dailyRequestyQuota",
        "dailyManifestQuota",
        "dailyZhipuQuota",
        "dailyTeamorouterQuota",
    )
    try:
        async with state.redis_client.pipeline(transaction=False) as pipe:
            for f in fields:
                pipe.set(f"quota:{uid}:{f}", 0, ex=172800)
            pipe.set(f"quota:{uid}:last_reset", today.isoformat(), ex=172800)
            await pipe.execute()
        logger.info("quota_reset_redis_only user_id=%s day=%s", uid, today.date())
    except Exception as e:
        logger.warning("quota_reset_redis_failed user_id=%s error=%s", uid, e)
    return user_doc


# ── The auth dependency ──────────────────────────────────────────────────────
async def get_current_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials = Depends(security),
) -> dict:
    """
    Single source of truth for auth.

    Side effect: populates ``request.state.user`` so the rate-limit
    middleware (api.rate_limiter.rate_limit_middleware) can see the
    authenticated tier without re-decoding the token. Failure to set
    this attribute silently disables per-tier RPM enforcement.
    """
    if not state.db_available:
        raise HTTPException(status_code=503, detail="Database unavailable")

    token = credentials.credentials

    # -- Path 1: Google ID token --
    try:
        logger.debug("google_token_verification_started")
        idinfo = id_token.verify_oauth2_token(
            token,
            google_requests.Request(),
            GOOGLE_CLIENT_ID,
        )
        if idinfo.get("iss") not in ("accounts.google.com", "https://accounts.google.com"):
            logger.warning("google_token_invalid_issuer issuer=%s", idinfo.get("iss"))
            raise HTTPException(status_code=401, detail="Invalid token issuer")
        if not idinfo.get("email_verified"):
            logger.warning("google_token_email_not_verified")
            raise HTTPException(status_code=401, detail="Email not verified with Google")
        google_id = idinfo.get("sub")
        user_email = idinfo.get("email")
        logger.info("google_token_verified google_id=%s email=%s", google_id, user_email)
        user_doc = await state.users_col.find_one({"googleId": google_id})
        if not user_doc:
            logger.info("creating_new_google_user google_id=%s", google_id)
            user_doc = await _create_user_from_google(idinfo)
        else:
            user_doc = await _reset_quotas_if_needed(user_doc)
            await state.users_col.update_one(
                {"_id": user_doc["_id"]},
                {"$set": {"lastUsageDate": datetime.now(timezone.utc)}}
            )
            logger.info("existing_google_user_logged_in google_id=%s", google_id)
        with contextlib.suppress(Exception):
            request.state.user = user_doc
        return user_doc
    except ValueError as e:
        logger.warning("google_token_verify_failed error=%s", str(e))
    except HTTPException:
        raise
    except Exception as e:
        logger.error("google_auth_flow_failed error=%s", str(e), exc_info=True)

    # -- Path 2: internal JWT --
    payload = decode_token(token)
    if not payload:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    user_doc = await state.users_col.find_one({"email": payload.get("sub")})
    if not user_doc:
        raise HTTPException(status_code=401, detail="User not found")
    user_doc = await _reset_quotas_if_needed(user_doc)
    with contextlib.suppress(Exception):
        request.state.user = user_doc
    return user_doc


async def validate_mcp_scope(request: Request, user: dict = Depends(get_current_user)) -> None:
    """Validate that the authenticated user has MCP access scope enabled"""
    # Check if user has mcp scope in their permissions
    if "mcp" not in user.get("scopes", []):
        raise HTTPException(status_code=403, detail="MCP access not enabled for this user")
    # Verify workspace access if X-Workspace-Id is present
    workspace_id = request.headers.get("X-Workspace-Id")
    if workspace_id and workspace_id not in user.get("workspaces", []):
        raise HTTPException(status_code=403, detail=f"No access to workspace {workspace_id}")


# ── Email login (dev/testing) ────────────────────────────────────────────────


class EmailLoginRequest(BaseModel):
    email: EmailStr


@router.post("/api/auth/email")
async def email_login(data: EmailLoginRequest):
    """
    Email login endpoint with production-grade error handling and logging.
    Auto-creates users on first login with proper validation.
    """
    try:
        user_email = data.email.lower().strip()
        logger.info("email_login_request email=%s", user_email)

        if not state.db_available:
            logger.error("email_login_db_unavailable email=%s", user_email)
            raise HTTPException(status_code=503, detail="Database temporarily unavailable. Please try again in a few moments.")

        user = await state.users_col.find_one({"email": user_email})
        if not user:
            logger.info("email_login_creating_new_user email=%s", user_email)
            try:
                new_user = _new_user_doc(
                    is_admin=user_email == ADMIN_EMAIL,
                    email=user_email,
                    createdAt=datetime.now(timezone.utc),
                )
                result = await state.users_col.insert_one(new_user)
                user = await state.users_col.find_one({"_id": result.inserted_id})
                logger.info("email_login_new_user_created email=%s", user_email)
            except Exception as e:
                logger.error("email_login_user_creation_failed email=%s error=%s", user_email, str(e), exc_info=True)
                raise HTTPException(status_code=500, detail="Failed to create user account. Please try again.")
        else:
            user = await _reset_quotas_if_needed(user)
            await state.users_col.update_one(
                {"_id": user["_id"]},
                {"$set": {"lastUsageDate": datetime.now(timezone.utc)}}
            )
            logger.info("email_login_existing_user_logged_in email=%s", user_email)

        token = create_access_token({"sub": user["email"]})
        logger.info("email_login_success email=%s", user_email)
        return {"token": token, "success": True}

    except HTTPException:
        raise
    except Exception as e:
        logger.error("email_login_failed email=%s error=%s", data.email, str(e), exc_info=True)
        raise HTTPException(status_code=500, detail="Email login failed. Please try again.")


# ── GitHub OAuth ─────────────────────────────────────────────────────────────


@router.get("/api/auth/github")
async def github_login():
    """
    Initiate GitHub OAuth flow with production validation and logging.
    """
    try:
        logger.info("github_login_initiated")
        if not GITHUB_CLIENT_ID or not GITHUB_REDIRECT_URI:
            logger.error("github_oauth_not_configured")
            raise HTTPException(status_code=503, detail="GitHub OAuth not properly configured. Please contact administrator.")
        params = {
            "client_id": GITHUB_CLIENT_ID,
            "redirect_uri": GITHUB_REDIRECT_URI,
            "scope": "user:email",
            "response_type": "code",
            "state": secrets.token_urlsafe(16),
        }
        auth_url = f"https://github.com/login/oauth/authorize?{urllib.parse.urlencode(params)}"
        logger.info("github_login_redirecting url=%s", auth_url[:100])
        return RedirectResponse(url=auth_url)
    except HTTPException:
        raise
    except Exception as e:
        logger.error("github_login_init_failed error=%s", str(e), exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to initiate GitHub login. Please try again.")


@router.get("/api/auth/github/callback")
async def github_callback(
    request: Request,
    code: str,
    oauth_state: str | None = Query(default=None, alias="state"),
):
    """
    GitHub OAuth callback with production-grade error handling and logging.
    The query param ``state`` is bound to ``oauth_state`` (via Query alias)
    so the module-level ``state`` container is not shadowed.
    """
    if not GITHUB_CLIENT_ID or not GITHUB_CLIENT_SECRET:
        logger.error("github_oauth_not_configured")
        raise HTTPException(status_code=503, detail="GitHub OAuth not configured. Please contact administrator.")

    if not code:
        logger.warning("github_callback_missing_code")
        raise HTTPException(status_code=400, detail="Missing authorization code from GitHub")

    try:
        client = get_http_client()
        resp = await client.post(
            "https://github.com/login/oauth/access_token",
            headers={
                "Accept": "application/json",
                "User-Agent": "AXELR-AI/1.0"
            },
            json={
                "client_id": GITHUB_CLIENT_ID,
                "client_secret": GITHUB_CLIENT_SECRET,
                "code": code,
                "redirect_uri": GITHUB_REDIRECT_URI,
                "state": oauth_state,
            },
            timeout=15.0,
        )
        resp.raise_for_status()
        token_data = resp.json()

        if "error" in token_data:
            error_msg = token_data.get("error_description", token_data["error"])
            logger.error("github_token_exchange_error error=%s", error_msg)
            raise HTTPException(status_code=400, detail=f"GitHub authentication failed: {error_msg}")

        access_token = token_data.get("access_token")
        if not access_token:
            logger.error("github_no_access_token_in_response")
            raise HTTPException(status_code=500, detail="Failed to obtain access token from GitHub")

    except HTTPException:
        raise
    except Exception as e:
        logger.error("github_token_exchange_failed error=%s", str(e), exc_info=True)
        raise HTTPException(status_code=503, detail="GitHub authentication service unavailable. Please try again later.")

    user_headers = {"Authorization": f"Bearer {access_token}", "User-Agent": "AXELR-AI/1.0"}
    try:
        user_resp = await client.get(
            "https://api.github.com/user",
            headers=user_headers,
            timeout=15.0,
        )
        user_resp.raise_for_status()
        user_data = user_resp.json()
        logger.info("github_user_fetched user_id=%s login=%s", user_data.get("id"), user_data.get("login"))
    except Exception as e:
        logger.error("github_user_fetch_failed error=%s", str(e), exc_info=True)
        raise HTTPException(status_code=503, detail="Failed to fetch GitHub profile. Please try again.")

    primary_email = None
    try:
        email_resp = await client.get(
            "https://api.github.com/user/emails",
            headers=user_headers,
            timeout=15.0,
        )
        email_resp.raise_for_status()
        emails = email_resp.json()
        primary_email = next(
            (e["email"] for e in emails if e.get("primary") and e.get("verified")),
            next((e["email"] for e in emails if e.get("verified")), None)
        )
        logger.info("github_email_fetched has_primary=%s", primary_email is not None)
    except Exception as e:
        logger.warning("github_email_fetch_failed error=%s", str(e))

    if not primary_email:
        primary_email = user_data.get("email") or f"github-user-{user_data['id']}@users.noreply.github.com"

    if not state.db_available:
        logger.error("github_db_unavailable")
        raise HTTPException(status_code=503, detail="Database unavailable. Please try again in a few moments.")

    github_id = str(user_data["id"])
    user_login = user_data.get("login", "")
    user_name = user_data.get("name") or user_login

    try:
        user_doc = await state.users_col.find_one({"githubId": github_id})
        if not user_doc:
            logger.info("creating_new_github_user github_id=%s login=%s", github_id, user_login)
            new_user = _new_user_doc(
                is_admin=primary_email == ADMIN_EMAIL,
                githubId=github_id,
                email=primary_email,
                displayName=user_name,
                createdAt=datetime.now(timezone.utc),
            )
            result = await state.users_col.insert_one(new_user)
            user_doc = await state.users_col.find_one({"_id": result.inserted_id})
            logger.info("new_github_user_created email=%s", primary_email)
        else:
            await state.users_col.update_one(
                {"_id": user_doc["_id"]},
                {
                    "$set": {
                        "lastUsageDate": datetime.now(timezone.utc),
                        "displayName": user_name or user_doc.get("displayName"),
                        "email": primary_email or user_doc.get("email")
                    }
                },
            )
            user_doc = await state.users_col.find_one({"_id": user_doc["_id"]})
            user_doc = await _reset_quotas_if_needed(user_doc)
            logger.info("existing_github_user_logged_in email=%s", primary_email)

    except Exception as e:
        logger.error("github_user_operation_failed error=%s", str(e), exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to process user account. Please try again.")

    token = create_access_token({"sub": user_doc["email"]})
    redirect_url = f"{ORIGIN}/?auth=github&token={token}&success=true"
    logger.info("github_auth_success redirect_url=%s", redirect_url[:100])
    return RedirectResponse(url=redirect_url)


# ── WebAuthn (guarded — optional) ────────────────────────────────────────────

WEBAUTHN_AVAILABLE = False
try:
    from webauthn import (  # type: ignore
        generate_authentication_options,
        generate_registration_options,
        verify_authentication_response,
        verify_registration_response,
    )
    from webauthn.helpers.structs import (  # type: ignore
        AuthenticationCredential,
        AuthenticatorSelectionCriteria,
        PublicKeyCredentialDescriptor,
        RegistrationCredential,
        UserVerificationRequirement,
    )

    WEBAUTHN_AVAILABLE = True
    logger.info("webauthn_enabled")
except ImportError as e:
    logger.warning("webauthn_module_unavailable error=%s", e)


if WEBAUTHN_AVAILABLE:

    class WebAuthnRegistrationBeginRequest(BaseModel):
        email: EmailStr

    class WebAuthnRegistrationFinishRequest(BaseModel):
        email: EmailStr
        credential: dict

    class WebAuthnLoginBeginRequest(BaseModel):
        email: EmailStr

    class WebAuthnLoginFinishRequest(BaseModel):
        email: EmailStr
        credential: dict

    async def _get_user_for_webauthn(email: str) -> dict:
        if not state.db_available:
            raise HTTPException(status_code=503, detail="Database unavailable")
        user = await state.users_col.find_one({"email": email})
        if not user:
            raise HTTPException(status_code=404, detail="User not found")
        return user

    async def _store_webauthn_credential(user_id, credential_id, public_key, sign_count):
        await state.users_col.update_one(
            {"_id": user_id},
            {
                "$push": {
                    "webauthnCredentials": {
                        "credentialId": credential_id.hex(),
                        "publicKey": public_key.hex(),
                        "signCount": sign_count,
                        "transports": [],
                    }
                }
            },
        )

    @router.post("/api/auth/webauthn/register/begin")
    async def webauthn_register_begin(data: WebAuthnRegistrationBeginRequest):
        try:
            logger.info("webauthn_register_begin_request email=%s", data.email)
            user = await _get_user_for_webauthn(data.email)
            options = generate_registration_options(
                rp_id=RP_ID,
                rp_name=RP_NAME,
                user_id=user["_id"].binary,
                user_name=user.get("displayName", data.email),
                user_display_name=user.get("displayName", data.email),
                authenticator_selection=AuthenticatorSelectionCriteria(
                    user_verification=UserVerificationRequirement.PREFERRED,
                    resident_key="preferred",
                ),
            )
            await set_redis_cache(
                f"webauthn_challenge:{options.challenge}",
                {"email": data.email},
                ttl=300,
            )
            logger.info("webauthn_register_begin_success email=%s", data.email)
            return options.model_dump()
        except HTTPException:
            raise
        except Exception as e:
            logger.error("webauthn_register_begin_failed error=%s", str(e), exc_info=True)
            raise HTTPException(status_code=500, detail="Failed to initiate passkey registration. Please try again.")

    @router.post("/api/auth/webauthn/register/finish")
    async def webauthn_register_finish(data: WebAuthnRegistrationFinishRequest):
        try:
            logger.info("webauthn_register_finish_request email=%s", data.email)
            user = await _get_user_for_webauthn(data.email)
            challenge_token = data.credential.get("challenge")
            if not challenge_token:
                logger.warning("webauthn_register_finish_missing_challenge email=%s", data.email)
                raise HTTPException(status_code=400, detail="Missing challenge from registration response")
            challenge_data = await get_redis_cache(f"webauthn_challenge:{challenge_token}")
            if not challenge_data or challenge_data.get("email") != data.email:
                logger.warning("webauthn_register_finish_invalid_challenge email=%s", data.email)
                raise HTTPException(status_code=400, detail="Invalid or expired challenge. Please try registration again.")
            await delete_redis_cache(f"webauthn_challenge:{challenge_token}")
            try:
                credential = RegistrationCredential(**data.credential)
                verification = verify_registration_response(
                    credential=credential,
                    expected_challenge=challenge_token,
                    expected_rp_id=RP_ID,
                    expected_origin=ORIGIN,
                )
            except HTTPException:
                raise
            except Exception as e:
                logger.error("webauthn_registration_verify_failed email=%s error=%s", data.email, str(e), exc_info=True)
                raise HTTPException(status_code=400, detail="Passkey verification failed. Please try again.")
            await _store_webauthn_credential(
                user["_id"],
                verification.credential_id,
                verification.credential_public_key,
                verification.sign_count,
            )
            logger.info("webauthn_register_finish_success email=%s", data.email)
            return {"success": True, "message": "Passkey registered successfully"}
        except HTTPException:
            raise
        except Exception as e:
            logger.error("webauthn_register_finish_failed email=%s error=%s", data.email, str(e), exc_info=True)
            raise HTTPException(status_code=500, detail="Failed to complete passkey registration. Please try again.")

    @router.post("/api/auth/webauthn/login/begin")
    async def webauthn_login_begin(data: WebAuthnLoginBeginRequest):
        try:
            logger.info("webauthn_login_begin_request email=%s", data.email)
            user = await _get_user_for_webauthn(data.email)
            credentials = user.get("webauthnCredentials", [])
            if not credentials:
                logger.warning("webauthn_login_begin_no_credentials email=%s", data.email)
                raise HTTPException(status_code=400, detail="No passkeys registered for this user. Please register a passkey first.")
            allowed = [PublicKeyCredentialDescriptor(id=bytes.fromhex(c["credentialId"])) for c in credentials]
            options = generate_authentication_options(
                rp_id=RP_ID,
                challenge=secrets.token_urlsafe(32),
                allow_credentials=allowed,
                user_verification=UserVerificationRequirement.PREFERRED,
            )
            await set_redis_cache(
                f"webauthn_challenge:{options.challenge}",
                {"email": data.email},
                ttl=300,
            )
            logger.info("webauthn_login_begin_success email=%s", data.email)
            return options.model_dump()
        except HTTPException:
            raise
        except Exception as e:
            logger.error("webauthn_login_begin_failed email=%s error=%s", data.email, str(e), exc_info=True)
            raise HTTPException(status_code=500, detail="Failed to initiate passkey login. Please try again.")

    @router.post("/api/auth/webauthn/login/finish")
    async def webauthn_login_finish(data: WebAuthnLoginFinishRequest):
        try:
            logger.info("webauthn_login_finish_request email=%s", data.email)
            user = await _get_user_for_webauthn(data.email)
            challenge_token = data.credential.get("challenge")
            if not challenge_token:
                logger.warning("webauthn_login_finish_missing_challenge email=%s", data.email)
                raise HTTPException(status_code=400, detail="Missing challenge from login response")
            challenge_data = await get_redis_cache(f"webauthn_challenge:{challenge_token}")
            if not challenge_data or challenge_data.get("email") != data.email:
                logger.warning("webauthn_login_finish_invalid_challenge email=%s", data.email)
                raise HTTPException(status_code=400, detail="Invalid or expired challenge. Please try login again.")
            await delete_redis_cache(f"webauthn_challenge:{challenge_token}")
            stored = next(
                (c for c in user.get("webauthnCredentials", []) if c["credentialId"] == data.credential.get("id", "")),
                None,
            )
            if stored is None:
                logger.warning("webauthn_login_finish_credential_not_found email=%s", data.email)
                raise HTTPException(status_code=400, detail="Passkey not recognized. Please try a different passkey or register a new one.")
            try:
                credential = AuthenticationCredential(**data.credential)
                verification = verify_authentication_response(
                    credential=credential,
                    expected_challenge=challenge_token,
                    expected_rp_id=RP_ID,
                    expected_origin=ORIGIN,
                    credential_public_key=bytes.fromhex(stored["publicKey"]),
                    credential_current_sign_count=stored.get("signCount", 0),
                )
            except HTTPException:
                raise
            except Exception as e:
                logger.error("webauthn_login_verify_failed email=%s error=%s", data.email, str(e), exc_info=True)
                raise HTTPException(status_code=400, detail="Passkey verification failed. Please try again.")
            await state.users_col.update_one(
                {"_id": user["_id"], "webauthnCredentials.credentialId": stored["credentialId"]},
                {"$set": {"webauthnCredentials.$.signCount": verification.new_sign_count}},
            )
            token = create_access_token({"sub": user["email"]})
            logger.info("webauthn_login_finish_success email=%s", data.email)
            return {"success": True, "token": token}
        except HTTPException:
            raise
        except Exception as e:
            logger.error("webauthn_login_finish_failed email=%s error=%s", data.email, str(e), exc_info=True)
            raise HTTPException(status_code=500, detail="Failed to complete passkey login. Please try again.")


__all__ = [
    "WEBAUTHN_AVAILABLE",
    "create_access_token",
    "decode_token",
    "get_current_user",
    "hash_password",
    "router",
    "security",
    "verify_password",
]
