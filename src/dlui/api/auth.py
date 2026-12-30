"""Signing in, API tokens, and where dl-ui is signed in."""

from __future__ import annotations

import asyncio
import math
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field, StringConstraints

from dlui.api.common import Route, Svc
from dlui.auth import SESSION_COOKIE

router = APIRouter(route_class=Route)


class LoginRequest(BaseModel):
    username: str = Field(max_length=200)
    password: str = Field(max_length=1000)


class TokenCreate(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)]


def cookie_path(request: Request) -> str:
    return request.scope.get("root_path", "").rstrip("/") + "/"


def set_session_cookie(response: Response, request: Request, session_id: str, days: int) -> None:
    """A session's cookie, as signing in sets it, and as the session is renewed (else the
    browser drops it at its first Max-Age, however much it's used)."""
    response.set_cookie(
        SESSION_COOKIE,
        session_id,
        max_age=days * 86400,
        path=cookie_path(request),
        secure=request.url.scheme == "https",
        httponly=True,
        samesite="lax",
    )


@router.get("/auth/status")
async def auth_status(request: Request, response: Response, svc: Svc) -> dict[str, Any]:
    principal = await svc.auth.authenticate(request.headers, request.cookies)
    if principal and principal.renewed:
        days = svc.settings.session_days
        set_session_cookie(response, request, request.cookies[SESSION_COOKIE], days)
    return {
        "enabled": svc.auth.enabled,
        "authenticated": principal is not None,
        "user": principal and principal.name,
        "via": principal and principal.kind,
    }


@router.post("/auth/login")
async def login(
    body: LoginRequest, request: Request, response: Response, svc: Svc
) -> dict[str, Any]:
    if not svc.auth.enabled:
        return {"authenticated": True, "user": None}
    client = request.client.host if request.client else "unknown"
    if wait := svc.auth.throttle.retry_after(client):
        minutes = math.ceil(wait / 60)
        raise HTTPException(
            429,
            f"Too many failed sign-in attempts. "
            f"Try again in {minutes} minute{'' if minutes == 1 else 's'}.",
        )
    if not svc.auth.check_credentials(body.username, body.password):
        svc.auth.throttle.failed(client)
        await asyncio.sleep(0.5)  # slow down guessing
        raise HTTPException(401, "Incorrect username or password")
    svc.auth.throttle.succeeded(client)
    session_id = await svc.auth.create_session(request.headers.get("user-agent"))
    set_session_cookie(response, request, session_id, svc.settings.session_days)
    return {"authenticated": True, "user": svc.auth.username}


@router.post("/auth/logout", status_code=204)
async def logout(request: Request, response: Response, svc: Svc) -> None:
    if session_id := request.cookies.get(SESSION_COOKIE):
        await svc.auth.delete_session(session_id)
    response.delete_cookie(SESSION_COOKIE, path=cookie_path(request))


def require_session(request: Request, svc: Svc) -> None:
    """API tokens can't manage tokens or sign-ins: a leaked token must not mint new ones,
    nor sign its owner out."""
    principal = getattr(request.state, "principal", None)
    if svc.auth.enabled and (principal is None or principal.kind != "session"):
        raise HTTPException(403, "Sign in to the web UI to manage API tokens and sign-ins")


SessionOnly = Depends(require_session)


@router.get("/auth/tokens", dependencies=[SessionOnly])
async def list_tokens(svc: Svc) -> list[dict[str, Any]]:
    return await svc.auth.list_tokens()


@router.post("/auth/tokens", status_code=201, dependencies=[SessionOnly])
async def create_token(body: TokenCreate, svc: Svc) -> dict[str, Any]:
    if not svc.auth.enabled:
        raise HTTPException(409, "Authentication is off (DLUI_AUTH=none); tokens aren't needed")
    record, token = await svc.auth.create_token(body.name.strip())
    return {**record, "token": token}


@router.delete("/auth/tokens/{token_id}", status_code=204, dependencies=[SessionOnly])
async def revoke_token(token_id: str, svc: Svc) -> None:
    if not await svc.auth.revoke_token(token_id):
        raise HTTPException(404, "Token not found")


@router.get("/auth/sessions", dependencies=[SessionOnly])
async def list_sessions(request: Request, svc: Svc) -> list[dict[str, Any]]:
    """Where dl-ui is signed in, last used first; ``current`` is this browser."""
    if not svc.auth.enabled:
        return []
    return await svc.auth.list_sessions(request.cookies.get(SESSION_COOKIE))


@router.delete("/auth/sessions/{session_id}", status_code=204, dependencies=[SessionOnly])
async def end_session(session_id: str, svc: Svc) -> None:
    """Sign a browser out (this one too, if it's this one's id)."""
    if not await svc.auth.end_sessions(session_id):
        raise HTTPException(404, "Sign-in not found")


@router.delete("/auth/sessions", dependencies=[SessionOnly])
async def end_other_sessions(request: Request, svc: Svc) -> dict[str, int]:
    """Sign out everywhere but here; how many sign-ins ended."""
    if not svc.auth.enabled:
        return {"ended": 0}
    return {"ended": await svc.auth.end_sessions(but=request.cookies.get(SESSION_COOKIE))}
