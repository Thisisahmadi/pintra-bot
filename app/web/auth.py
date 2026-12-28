from __future__ import annotations

import time
from collections import defaultdict
from typing import Dict, List, Optional

from fastapi import Request
from fastapi.responses import RedirectResponse
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from app.config import get_settings
from app.utils import verify_password

SESSION_COOKIE_NAME = "pintra_admin_session"
USER_SESSION_COOKIE_NAME = "pintra_user_session"
SESSION_MAX_AGE = 60 * 60 * 24  # 24 hours
USER_SESSION_MAX_AGE = 60 * 60 * 24 * 90  # 90 days persistent PWA login

# In-memory sliding window rate limiter for login attempts
_failed_attempts: Dict[str, List[float]] = defaultdict(list)
RATE_LIMIT_WINDOW = 600  # 10 minutes
RATE_LIMIT_MAX = 5


def _serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_settings().session_secret, salt="pintra-admin")


def get_client_ip(request: Request) -> str:
    cf = request.headers.get("ar-real-ip") or request.headers.get("x-forwarded-for")
    if cf:
        return cf.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def is_rate_limited(ip: str) -> bool:
    now = time.monotonic()
    recent = [t for t in _failed_attempts[ip] if now - t < RATE_LIMIT_WINDOW]
    _failed_attempts[ip] = recent
    return len(recent) >= RATE_LIMIT_MAX


def record_failed_login(ip: str) -> None:
    _failed_attempts[ip].append(time.monotonic())


def clear_failed_logins(ip: str) -> None:
    _failed_attempts.pop(ip, None)


def check_admin_credentials(username: str, password: str) -> bool:
    settings = get_settings()
    if username != settings.admin_username:
        return False
    if settings.admin_password_hash:
        return verify_password(password, settings.admin_password_hash)
    if settings.admin_password:
        return password == settings.admin_password
    return False


def create_session_token(username: str) -> str:
    return _serializer().dumps({"u": username})


def get_logged_in_admin(request: Request) -> Optional[str]:
    token = request.cookies.get(SESSION_COOKIE_NAME)
    if not token:
        return None
    try:
        data = _serializer().loads(token, max_age=SESSION_MAX_AGE)
        if isinstance(data, dict) and data.get("u") == get_settings().admin_username:
            return str(data["u"])
    except (BadSignature, SignatureExpired):
        return None
    return None


def require_admin_redirect(request: Request) -> Optional[RedirectResponse]:
    if get_logged_in_admin(request) is None:
        admin_path = get_settings().normalized_admin_path
        return RedirectResponse(url=f"{admin_path}/login", status_code=303)
    return None


def _user_serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_settings().session_secret, salt="pintra-portal-user")


def _magic_serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_settings().session_secret, salt="pintra-magic-login")


MAGIC_TOKEN_MAX_AGE = 60 * 60 * 24  # 24 hours
IP_HANDOFF_TTL = 60 * 15            # 15 minutes (for iOS/Android Add-to-Home-Screen handoff)
_recent_ip_handoff: Dict[str, tuple[int, float]] = {}


def create_magic_login_token(customer_id: int) -> str:
    return _magic_serializer().dumps({"cid": int(customer_id)})


def verify_magic_login_token(token: str) -> Optional[int]:
    if not token:
        return None
    try:
        data = _magic_serializer().loads(token, max_age=MAGIC_TOKEN_MAX_AGE)
        if isinstance(data, dict) and isinstance(data.get("cid"), int):
            return int(data["cid"])
    except (BadSignature, SignatureExpired):
        return None
    return None


def record_ip_handoff(ip: str, customer_id: int) -> None:
    if not ip or ip == "unknown":
        return
    _recent_ip_handoff[ip] = (int(customer_id), time.monotonic() + IP_HANDOFF_TTL)


def clear_ip_handoff(ip: str) -> None:
    _recent_ip_handoff.pop(ip, None)


def lookup_ip_handoff(ip: str) -> Optional[int]:
    if not ip or ip == "unknown":
        return None
    entry = _recent_ip_handoff.get(ip)
    if not entry:
        return None
    cid, exp = entry
    if time.monotonic() > exp:
        _recent_ip_handoff.pop(ip, None)
        return None
    return cid


def create_user_session_token(customer_id: int) -> str:
    return _user_serializer().dumps({"cid": int(customer_id)})


def set_persistent_user_cookie(response, customer_id: int) -> None:
    """Sets/refreshes a sliding 90-day persistent cookie so PWA users stay logged in."""
    token = create_user_session_token(customer_id)
    response.set_cookie(
        key=USER_SESSION_COOKIE_NAME,
        value=token,
        max_age=USER_SESSION_MAX_AGE,
        httponly=True,
        secure=get_settings().cookie_secure,
        samesite="lax",
    )


def get_logged_in_customer_id(request: Request) -> Optional[int]:
    token = request.cookies.get(USER_SESSION_COOKIE_NAME)
    if not token:
        return None
    try:
        data = _user_serializer().loads(token, max_age=USER_SESSION_MAX_AGE)
        if isinstance(data, dict) and isinstance(data.get("cid"), int):
            return int(data["cid"])
    except (BadSignature, SignatureExpired):
        return None
    return None
