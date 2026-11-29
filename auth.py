from __future__ import annotations

import hashlib
import hmac
import secrets
import time

from fastapi import HTTPException, Request, Response
from starlette.requests import HTTPConnection

from config import settings

AUTH_COOKIE_NAME = "squad_auth"
AUTH_MAX_AGE = 90 * 24 * 60 * 60  # 90 days


def is_auth_required() -> bool:
    return bool(settings.squad_password)


def _password_fingerprint() -> str:
    return hashlib.sha256(settings.squad_password.encode("utf-8")).hexdigest()[:16]


def _sign(payload: str) -> str:
    return hmac.new(
        settings.auth_secret.encode("utf-8"),
        payload.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def verify_password(password: str) -> bool:
    if not is_auth_required():
        return True
    return secrets.compare_digest(
        password.encode("utf-8"),
        settings.squad_password.encode("utf-8"),
    )


def create_auth_token() -> str:
    issued_at = int(time.time())
    payload = f"v1:{issued_at}:{_password_fingerprint()}"
    signature = _sign(payload)
    return f"{payload}:{signature}"


def verify_auth_token(token: str | None) -> bool:
    if not is_auth_required():
        return True
    if not token:
        return False

    parts = token.split(":")
    if len(parts) != 4:
        return False
    version, issued_str, pw_fp, signature = parts
    if version != "v1":
        return False
    try:
        issued_at = int(issued_str)
    except ValueError:
        return False

    now = int(time.time())
    if issued_at > now + 60 or (now - issued_at) > AUTH_MAX_AGE:
        return False

    if not secrets.compare_digest(pw_fp, _password_fingerprint()):
        return False

    expected_sig = _sign(f"{version}:{issued_str}:{pw_fp}")
    return secrets.compare_digest(signature, expected_sig)


def is_https_request(conn: HTTPConnection) -> bool:
    forwarded_proto = conn.headers.get("x-forwarded-proto", "")
    if forwarded_proto:
        first_proto = forwarded_proto.split(",")[0].strip().lower()
        if first_proto == "https":
            return True
    return conn.url.scheme == "https"


def is_authenticated(conn: HTTPConnection) -> bool:
    if not is_auth_required():
        return True
    token = conn.cookies.get(AUTH_COOKIE_NAME)
    return verify_auth_token(token)


def require_auth(request: Request) -> None:
    if not is_authenticated(request):
        raise HTTPException(status_code=401, detail="Authentication required")


def set_auth_cookie(response: Response, request: Request) -> None:
    token = create_auth_token()
    response.set_cookie(
        key=AUTH_COOKIE_NAME,
        value=token,
        max_age=AUTH_MAX_AGE,
        httponly=True,
        samesite="lax",
        secure=is_https_request(request),
        path="/",
    )


def clear_auth_cookie(response: Response, request: Request) -> None:
    response.delete_cookie(
        key=AUTH_COOKIE_NAME,
        httponly=True,
        samesite="lax",
        secure=is_https_request(request),
        path="/",
    )
