"""
auth.py - login, JWT tokens and role checking (RBAC).

Everything uses only the Python standard library + FastAPI + Pydantic:
  * create_token()   builds a JWT:  header.payload.signature  (HMAC SHA256)
  * decode_token()   checks the signature and the expiry time
  * get_current_user the dependency that reads the Bearer token
  * require_role()   the reusable dependency that checks the user's role
"""
import base64
import hashlib
import hmac
import json
import time
from typing import Optional

from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel

import config


# ---------------------------------------------------------------- models
class LoginRequest(BaseModel):
    username: str
    password: str


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"


class TokenData(BaseModel):
    username: str
    role: str


# ------------------------------------------------- users and role levels
# DUMMY users for learning. A real app would keep hashed passwords in a database.
USERS = {
    "bronze_user": {"password": "bronze123", "role": "bronze"},
    "silver_user": {"password": "silver123", "role": "silver"},
    "gold_user": {"password": "gold123", "role": "gold"},
}

# A higher number means more access. Gold (3) can open everything Silver (2) and Bronze (1) can.
ROLE_LEVELS = {"bronze": 1, "silver": 2, "gold": 3}


def authenticate_user(username: str, password: str) -> Optional[dict]:
    """Return the user if the username and password match, otherwise None."""
    user = USERS.get(username)
    if user is None or not hmac.compare_digest(user["password"], password):
        return None
    return {"username": username, "role": user["role"]}


# ------------------------------------------------------------------- JWT
def _b64encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _b64decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _sign(message: str) -> str:
    digest = hmac.new(config.JWT_SECRET_KEY.encode(), message.encode(), hashlib.sha256).digest()
    return _b64encode(digest)


def create_token(username: str, role: str, expires_minutes: Optional[float] = None) -> str:
    """Build a signed JWT holding the username, the role and an expiry time."""
    minutes = config.JWT_EXPIRE_MINUTES if expires_minutes is None else expires_minutes
    header = {"alg": "HS256", "typ": "JWT"}
    payload = {"username": username, "role": role, "exp": int(time.time() + minutes * 60)}
    signing_input = (
        _b64encode(json.dumps(header, separators=(",", ":")).encode())
        + "."
        + _b64encode(json.dumps(payload, separators=(",", ":")).encode())
    )
    return signing_input + "." + _sign(signing_input)


def decode_token(token: str) -> dict:
    """Return the payload if the token is genuine and not expired, otherwise raise ValueError."""
    parts = token.split(".")
    if len(parts) != 3:
        raise ValueError("Malformed token")
    signing_input = parts[0] + "." + parts[1]
    if not hmac.compare_digest(_sign(signing_input), parts[2]):
        raise ValueError("Invalid signature")
    try:
        payload = json.loads(_b64decode(parts[1]))
    except (ValueError, UnicodeDecodeError):
        raise ValueError("Malformed token")
    if not isinstance(payload, dict) or payload.get("exp", 0) < time.time():
        raise ValueError("Token expired")
    return payload


# ------------------------------------------------------------ dependencies
# auto_error=False lets us send our own clear 401 when the header is missing.
bearer_scheme = HTTPBearer(auto_error=False)


def get_current_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(bearer_scheme),
) -> TokenData:
    """Read the Bearer token, verify it and return the username and role."""
    unauthorized = HTTPException(
        status_code=401,
        detail="Invalid or expired token",
        headers={"WWW-Authenticate": "Bearer"},
    )
    if credentials is None:
        raise unauthorized
    try:
        payload = decode_token(credentials.credentials)
    except ValueError:
        raise unauthorized
    username, role = payload.get("username"), payload.get("role")
    if not username or role not in ROLE_LEVELS:
        raise unauthorized
    return TokenData(username=username, role=role)


def require_role(required_role: str):
    """
    Reusable role check. Use it like:  Depends(require_role("silver"))
    It lets the user in when their role level is the same as or higher than required_role.
    """
    def role_checker(user: TokenData = Depends(get_current_user)) -> TokenData:
        if ROLE_LEVELS[user.role] < ROLE_LEVELS[required_role]:
            raise HTTPException(
                status_code=403,
                detail=f"Access denied: '{required_role}' role or higher is required (you are '{user.role}')",
            )
        return user

    return role_checker
