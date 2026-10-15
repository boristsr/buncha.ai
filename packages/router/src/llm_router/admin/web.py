"""Server-side-rendered auth pages: login, signup (gated), profile, dashboard stub (§10.1, §10.4)."""
from __future__ import annotations

from datetime import timedelta
from pathlib import Path

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from ..auth.csrf import get_csrf_token, set_csrf_cookie, validate_csrf
from ..auth.deps import get_current_user
from ..auth.flash import clear_flash, peek_flash, set_flash
from ..auth.sessions import clear_session_cookie, set_session_cookie
from ..auth.tokens import generate_tunnel_token, hash_token
from ..command import generate_docker_command
from ..config import get_settings
from ..db import session_scope
from ..models import ConnectMode, InviteCode, Server, User, utcnow
from ..monitor import analytics
from ..security import hash_password, needs_rehash, verify_password
from ..tunnel.registry import registry

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

MIN_PASSWORD_LEN = 8

router = APIRouter()


def render(request: Request, name: str, *, user: User | None = None,
           status_code: int = 200, **extra):
    token = get_csrf_token(request)
    flash = peek_flash(request)
    context = {"csrf_token": token, "user": user, "flash": flash, **extra}
    response = templates.TemplateResponse(request, name, context, status_code=status_code)
    set_csrf_cookie(response, token)
    if flash:
        clear_flash(response)
    return response


async def _redirect(request: Request, url: str, *, category: str | None = None,
                    message: str | None = None) -> RedirectResponse:
    response = RedirectResponse(url, status_code=303)
    if category and message:
        set_flash(response, category, message)
    # keep a CSRF cookie available for the next form render
    set_csrf_cookie(response, get_csrf_token(request))
    return response


# --------------------------------------------------------------------------- login
@router.get("/login")
async def login_form(request: Request, user: User | None = Depends(get_current_user)):
    if user is not None:
        return RedirectResponse("/", status_code=303)
    return render(request, "login.html", error=None)


@router.post("/login")
async def login_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    csrf_token: str = Form(...),
    db: AsyncSession = Depends(session_scope),
):
    validate_csrf(request, csrf_token)
    user = (await db.exec(select(User).where(User.username == username))).first()
    if user is None or not user.is_active or not verify_password(user.password_hash, password):
        return render(request, "login.html", error="Invalid username or password.",
                      status_code=401, username=username)
    if needs_rehash(user.password_hash):
        user.password_hash = hash_password(password)
        db.add(user)
        await db.commit()
    response = RedirectResponse("/", status_code=303)
    set_session_cookie(response, user.id)
    set_csrf_cookie(response, get_csrf_token(request))
    return response


@router.post("/logout")
async def logout_submit(request: Request, csrf_token: str = Form(...)):
    validate_csrf(request, csrf_token)
    response = await _redirect(request, "/login", category="info", message="Signed out.")
    clear_session_cookie(response)
    return response


# --------------------------------------------------------------------------- signup (gated)
@router.get("/signup")
async def signup_form(request: Request, user: User | None = Depends(get_current_user)):
    if user is not None:
        return RedirectResponse("/", status_code=303)
    return render(request, "signup.html", errors=[], username="", code="")


@router.post("/signup")
async def signup_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    code: str = Form(default=""),
    csrf_token: str = Form(...),
    db: AsyncSession = Depends(session_scope),
):
    validate_csrf(request, csrf_token)
    username = username.strip()
    code = code.strip()
    errors: list[str] = []

    if not username or len(username) < 3:
        errors.append("Username must be at least 3 characters.")
    if len(password) < MIN_PASSWORD_LEN:
        errors.append(f"Password must be at least {MIN_PASSWORD_LEN} characters.")
    if username and (await db.exec(select(User).where(User.username == username))).first():
        errors.append("That username is already taken.")

    invite: InviteCode | None = None
    if not code:
        errors.append("Signup is gated — an invite code is required.")
    else:
        invite = await db.get(InviteCode, code)
        if invite is None:
            errors.append("Invalid invite code.")
        elif invite.expires_at < utcnow():
            errors.append("That invite code has expired.")
        elif invite.use_count >= invite.max_uses:
            errors.append("That invite code has already been used.")

    if errors:
        return render(request, "signup.html", errors=errors, username=username, code=code,
                      status_code=422)

    user = User(username=username, password_hash=hash_password(password), is_admin=False)
    db.add(user)
    await db.commit()
    await db.refresh(user)

    invite.use_count += 1
    db.add(invite)
    await db.commit()

    response = RedirectResponse("/", status_code=303)
    set_session_cookie(response, user.id)
    set_csrf_cookie(response, get_csrf_token(request))
    set_flash(response, "success", f"Welcome, {username}!")
    return response


# --------------------------------------------------------------------------- profile
@router.get("/profile")
async def profile(request: Request, user: User | None = Depends(get_current_user)):
    if user is None:
        return RedirectResponse("/login", status_code=303)
    return render(request, "profile.html", user=user, errors=[])


@router.post("/profile/password")
async def profile_password(
    request: Request,
    current_password: str = Form(...),
    new_password: str = Form(...),
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    if user is None:
        return RedirectResponse("/login", status_code=303)
    validate_csrf(request, csrf_token)

    errors: list[str] = []
    if not verify_password(user.password_hash, current_password):
        errors.append("Current password is incorrect.")
    if len(new_password) < MIN_PASSWORD_LEN:
        errors.append(f"New password must be at least {MIN_PASSWORD_LEN} characters.")
    if errors:
        return render(request, "profile.html", user=user, errors=errors, status_code=422)

    user.password_hash = hash_password(new_password)
    db.add(user)
    await db.commit()
    return await _redirect(request, "/profile", category="success", message="Password updated.")


# --------------------------------------------------------------------------- dashboard
@router.get("/")
async def dashboard(
    request: Request,
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    if user is None:
        return RedirectResponse("/login", status_code=303)
    since = utcnow() - timedelta(hours=24)
    scope = None if user.is_admin else user.id  # admins see everything (§10.1)
    servers = await analytics.server_status(db, user_id=user.id, is_admin=user.is_admin)
    recent = await analytics.recent_activity(db, user_id=scope, limit=15)
    stats = await analytics.summary(db, since=since, user_id=scope)
    return render(
        request, "dashboard.html", user=user,
        servers=servers, recent=recent, stats=stats,
    )


# --------------------------------------------------------------------------- analytics
@router.get("/analytics")
async def analytics_page(
    request: Request,
    window: int = 24,
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    if user is None:
        return RedirectResponse("/login", status_code=303)
    window = max(1, min(window, 24 * 30))  # clamp the window to 1 hour .. 30 days
    since = utcnow() - timedelta(hours=window)
    scope = None if user.is_admin else user.id
    stats = await analytics.summary(db, since=since, user_id=scope)
    series = await analytics.usage_over_time(db, since=since, user_id=scope)
    by_server = await analytics.usage_by_server(db, since=since, user_id=scope)
    by_model = await analytics.usage_by_model(db, since=since, user_id=scope)
    return render(
        request, "analytics.html", user=user, window=window,
        stats=stats, series=series, by_server=by_server, by_model=by_model,
    )


# --------------------------------------------------------------------------- servers (registration flow)
async def _list_servers(user: User, db: AsyncSession) -> list[Server]:
    if user.is_admin:
        rows = (await db.exec(select(Server).order_by(Server.id))).all()
    else:
        rows = (await db.exec(select(Server).where(Server.owner_id == user.id).order_by(Server.id))).all()
    return rows


@router.get("/servers")
async def servers_page(
    request: Request,
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    if user is None:
        return RedirectResponse("/login", status_code=303)
    servers = await _list_servers(user, db)
    return render(request, "servers.html", user=user, servers=servers, command=None, created_name=None)


@router.post("/servers")
async def servers_register(
    request: Request,
    name: str = Form(...),
    engine_url: str = Form(default="http://127.0.0.1:8000"),
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    if user is None:
        return RedirectResponse("/login", status_code=303)
    validate_csrf(request, csrf_token)
    name = name.strip() or "server"
    engine_url = engine_url.strip() or "http://127.0.0.1:8000"

    token = generate_tunnel_token()
    server = Server(
        owner_id=user.id,
        name=name,
        connect_mode=ConnectMode.tunnel,
        engine_url=engine_url,
        tunnel_token_hash=hash_token(token),
    )
    db.add(server)
    await db.commit()
    await db.refresh(server)

    command = generate_docker_command(get_settings(), token, engine_url, request)
    servers = await _list_servers(user, db)
    return render(request, "servers.html", user=user, servers=servers, command=command, created_name=name)
