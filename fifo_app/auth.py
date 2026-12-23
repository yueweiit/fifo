"""Individual browser sessions and the existing integration credential."""

from datetime import timedelta
from hashlib import scrypt, sha256
from secrets import compare_digest, token_bytes, token_urlsafe
from threading import BoundedSemaphore, Lock
from time import monotonic
from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, Depends, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, SecretStr, StringConstraints
from sqlalchemy import select

from fifo_app.operations import (
    BusinessError,
    active_actor,
    audit,
    utc_now,
    write_transaction,
)

COOKIE = "fifo_session"
SESSION_SECONDS = 8 * 60 * 60
NewPassword = Annotated[SecretStr, Field(min_length=12, max_length=128)]
LoginName = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, to_lower=True, min_length=1, max_length=96
    ),
]
bearer = HTTPBearer(auto_error=False)
router = APIRouter(prefix="/api/v1/auth", tags=["Sign-in"])
hash_slots = BoundedSemaphore(4)


class LoginInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    login_name: LoginName
    password: Annotated[SecretStr, Field(min_length=1, max_length=128)]


class LoginAttempts:
    def __init__(self):
        self._windows: dict[str, tuple[float, int]] = {}
        self._lock = Lock()

    def charge(self, client: str) -> None:
        now = monotonic()
        with self._lock:
            if len(self._windows) >= 1024:
                self._windows = {
                    key: item for key, item in self._windows.items() if item[0] > now
                }
                if len(self._windows) >= 1024 and client not in self._windows:
                    raise BusinessError("login_throttled", 429)
            until, count = self._windows.get(client, (now, 0))
            if until <= now:
                until, count = now + 60, 0
            if count >= 15:
                raise BusinessError("login_throttled", 429)
            self._windows[client] = (until, count + 1)


def password_derivation(password: SecretStr, salt: bytes) -> str:
    if not hash_slots.acquire(blocking=False):
        raise BusinessError("login_throttled", 429)
    try:
        return scrypt(
            password.get_secret_value().encode("utf-8"),
            salt=salt,
            n=2**15,
            r=8,
            p=3,
            maxmem=64 * 1024 * 1024,
            dklen=32,
        ).hex()
    finally:
        hash_slots.release()


def hash_password(password: SecretStr) -> str:
    salt = token_bytes(16)
    return f"scrypt-v1${salt.hex()}${password_derivation(password, salt)}"


def valid_password(password: SecretStr, encoded: str | None) -> bool:
    version, _, parts = (encoded or "").partition("$")
    salt, _, expected = parts.partition("$")
    if version != "scrypt-v1" or len(salt) != 32 or len(expected) != 64:
        password_derivation(password, b"\0" * 16)
        return False
    try:
        salt_bytes = bytes.fromhex(salt)
    except ValueError:
        return False
    return compare_digest(password_derivation(password, salt_bytes), expected)


def require_browser_origin(request: Request) -> None:
    url = request.url
    loopbacks = {"localhost", "127.0.0.1", "::1"}
    if url.scheme != "https" and not (
        url.hostname in loopbacks
        and request.client
        and request.client.host in loopbacks
    ):
        raise BusinessError("secure_connection_required", 403)
    if request.headers.get("origin") != f"{url.scheme}://{url.netloc}":
        raise BusinessError("invalid_origin", 403)


def digest(session_token: str) -> str:
    return sha256(session_token.encode("utf-8")).hexdigest()


def authenticated(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> None:
    if credentials is not None:
        if not compare_digest(
            credentials.credentials.encode("utf-8"), request.app.state.token
        ):
            raise BusinessError("authentication_required", 401)
        request.state.auth_kind = "service"
        return
    session_token = request.cookies.get(COOKIE, "")
    if len(session_token) != 43 or not session_token.isascii():
        raise BusinessError("authentication_required", 401)
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        require_browser_origin(request)
    request.state.auth_kind = "session"
    request.state.session_digest = digest(session_token)


def request_actor(connection, request: Request) -> int:
    state = request.app.state
    if request.state.auth_kind == "service":
        actor = active_actor(connection, state.tables, state.login_name)
        connection.execution_options(fifo_service_actor=actor)
        return actor
    session, user = state.tables["auth_session"], state.tables["app_user"]
    actor = connection.scalar(
        select(session.c.user_id)
        .join(user, user.c.id == session.c.user_id)
        .where(
            session.c.session_digest == request.state.session_digest,
            session.c.revoked_at.is_(None),
            session.c.expires_at > utc_now(),
            user.c.status == "active",
        )
    )
    if actor is None:
        raise BusinessError("authentication_required", 401)
    return actor


def issue_session(connection, tables, user_id: int, recorded_at) -> str:
    token = token_urlsafe(32)
    connection.execute(
        tables["auth_session"]
        .insert()
        .values(
            user_id=user_id,
            session_digest=digest(token),
            expires_at=recorded_at + timedelta(seconds=SESSION_SECONDS),
        )
    )
    return token


def set_session_cookie(response: Response, request: Request, value: str) -> None:
    response.set_cookie(
        COOKIE,
        value,
        max_age=SESSION_SECONDS,
        path="/api/v1",
        httponly=True,
        secure=request.url.scheme == "https",
        samesite="strict",
    )


def revoke_sessions(
    connection, tables, user_id: int, now, *, session_digest=None
) -> None:
    sessions = tables["auth_session"]
    query = sessions.update().where(
        sessions.c.user_id == user_id,
        sessions.c.revoked_at.is_(None),
        sessions.c.expires_at > now,
    )
    if session_digest is not None:
        query = query.where(sessions.c.session_digest == session_digest)
    connection.execute(query.values(revoked_at=now))


@router.post("/login", status_code=204)
def login(request: Request, response: Response, body: LoginInput) -> None:
    require_browser_origin(request)
    state = request.app.state
    state.login_attempts.charge(request.client.host if request.client else "unknown")
    user, identity = state.tables["app_user"], state.tables["auth_identity"]
    query = (
        select(user.c.id, identity.c.password_hash)
        .join(
            identity,
            identity.c.user_id == user.c.id,
        )
        .where(
            identity.c.provider == "local",
            identity.c.subject_key == body.login_name,
            user.c.status == "active",
        )
    )
    with state.engine.connect() as connection:
        row = connection.execute(query).one_or_none()
    if not valid_password(body.password, row.password_hash if row else None):
        raise BusinessError("login_failed", 401)

    def sign_in(connection):
        enabled = connection.scalar(
            select(user.c.id)
            .where(user.c.id == row.id, user.c.status == "active")
            .with_for_update()
        )
        if not enabled or connection.execute(query).one_or_none() != row:
            raise BusinessError("login_failed", 401)
        now = utc_now()
        previous = request.cookies.get(COOKIE)
        if previous:
            session = state.tables["auth_session"]
            connection.execute(
                session.update()
                .where(
                    session.c.session_digest == digest(previous),
                    session.c.revoked_at.is_(None),
                )
                .values(revoked_at=now)
            )
        audit(
            connection,
            state.tables,
            request_id=uuid4().hex,
            actor_id=row.id,
            action="auth.login",
            entity_type="app_user",
            entity_id=row.id,
            values={},
            recorded_at=now,
        )
        return issue_session(connection, state.tables, row.id, now)

    set_session_cookie(response, request, write_transaction(state.engine, sign_in))


@router.post("/logout", status_code=204)
def logout(request: Request, response: Response) -> None:
    require_browser_origin(request)
    state = request.app.state
    session_token = request.cookies.get(COOKIE)
    if session_token:
        now = utc_now()
        session = state.tables["auth_session"]
        with state.engine.begin() as connection:
            connection.execute(
                session.update()
                .where(
                    session.c.session_digest == digest(session_token),
                    session.c.revoked_at.is_(None),
                )
                .values(revoked_at=now)
            )
    response.delete_cookie(
        COOKIE,
        path="/api/v1",
        httponly=True,
        secure=request.url.scheme == "https",
        samesite="strict",
    )
