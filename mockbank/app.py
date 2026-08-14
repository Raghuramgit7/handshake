"""MockBank — a stand-in for a legacy core-banking back-office screen set.

This is *infrastructure*, not a graded deliverable (see docs/DECISIONS.md D-010).
It exists to give the automation something realistically hostile to drive:
server-rendered table-soup, unstable control ids, an iframe shell, cookie
sessions with an idle timeout, and (from Phase 6) injectable faults.

Run:  uvicorn mockbank.app:app --port 8800
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated

from fastapi import Cookie, FastAPI, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from mockbank.data import find_member
from mockbank.render import control_id, money

TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
TEMPLATES.env.globals["control_id"] = control_id
TEMPLATES.env.filters["money"] = money

app = FastAPI(title="MockBank Core", docs_url=None, redoc_url=None)

SESSION_COOKIE = "MBSESSIONID"

# Cookie names are case-sensitive and FastAPI otherwise derives the name from the
# parameter, so the alias is load-bearing rather than cosmetic.
SidCookie = Annotated[str | None, Cookie(alias=SESSION_COOKIE)]


@dataclass
class Session:
    sid: str
    operator: str
    last_seen: float = field(default_factory=time.time)


SESSIONS: dict[str, Session] = {}

# Idle timeout in seconds. Deliberately generous by default so ordinary runs are
# not flaky; Phase 6 fault injection drives it to ~0 on demand to exercise the
# SESSION_EXPIRED recoverable condition.
IDLE_TIMEOUT_S = 30 * 60


def current_session(sid: str | None) -> Session | None:
    if not sid:
        return None
    sess = SESSIONS.get(sid)
    if sess is None:
        return None
    if time.time() - sess.last_seen > IDLE_TIMEOUT_S:
        SESSIONS.pop(sid, None)
        return None
    sess.last_seen = time.time()
    return sess


def page(request: Request, template: str, **ctx) -> HTMLResponse:
    return TEMPLATES.TemplateResponse(request, template, ctx)


def login_redirect() -> RedirectResponse:
    # Legacy apps bounce you to login mid-flow rather than returning 401.
    # That behaviour is the point: replay must detect it by page signature.
    return RedirectResponse("/login?expired=1", status_code=303)


# ---------------------------------------------------------------- auth


@app.get("/", response_class=HTMLResponse)
def root(mbsessionid: SidCookie = None):
    return RedirectResponse("/shell" if current_session(mbsessionid) else "/login", 303)


@app.get("/login", response_class=HTMLResponse)
def login_form(request: Request, expired: int = 0):
    return page(request, "login.html", expired=bool(expired))


@app.post("/login")
def login_submit(
    response: Response,
    operator: str = Form(default=""),
    password: str = Form(default=""),
):
    # Any non-empty credentials work. This is a mock; see brief §9 — never use
    # real credentials anywhere in this project.
    if not operator or not password:
        return RedirectResponse("/login?expired=0", status_code=303)
    sid = uuid.uuid4().hex
    SESSIONS[sid] = Session(sid=sid, operator=operator)
    resp = RedirectResponse("/shell", status_code=303)
    resp.set_cookie(SESSION_COOKIE, sid, httponly=True, samesite="lax")
    return resp


@app.get("/logout")
def logout(mbsessionid: SidCookie = None):
    SESSIONS.pop(mbsessionid or "", None)
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(SESSION_COOKIE)
    return resp


# ---------------------------------------------------------------- shell


@app.get("/shell", response_class=HTMLResponse)
def shell(request: Request, mbsessionid: SidCookie = None):
    """The app shell: an iframe-based frameset, as legacy admin consoles use.

    Content lives in a separate document from the chrome, so any automation that
    assumes one flat page will not find the controls.
    """
    if not current_session(mbsessionid):
        return login_redirect()
    return page(request, "shell.html")


@app.get("/nav", response_class=HTMLResponse)
def nav(request: Request, mbsessionid: SidCookie = None):
    if not current_session(mbsessionid):
        return login_redirect()
    return page(request, "nav.html")


# ---------------------------------------------------------------- member search


@app.get("/search", response_class=HTMLResponse)
def search_form(request: Request, mbsessionid: SidCookie = None):
    if not current_session(mbsessionid):
        return login_redirect()
    return page(request, "search.html", error=None, member_id="")


@app.post("/search", response_class=HTMLResponse)
def search_submit(
    request: Request,
    member_number: str = Form(default=""),
    mbsessionid: SidCookie = None,
):
    if not current_session(mbsessionid):
        return login_redirect()

    raw = (member_number or "").strip()

    # Validation error — a legitimate business outcome, not a crash.
    if not raw.isdigit() or len(raw) != 5:
        return page(
            request,
            "search.html",
            error="Member number must be exactly 5 digits.",
            member_id=raw,
        )

    member = find_member(raw)
    if member is None:
        # "Record not found" — also a business outcome the caller must be told about.
        return page(request, "search.html", error=f"No member found for {raw}.", member_id=raw)

    return RedirectResponse(f"/member/{member.member_id}", status_code=303)


@app.get("/member/{member_id}", response_class=HTMLResponse)
def member_detail(
    request: Request,
    member_id: str,
    mbsessionid: SidCookie = None,
):
    if not current_session(mbsessionid):
        return login_redirect()

    member = find_member(member_id)
    if member is None:
        return page(request, "search.html", error=f"No member found for {member_id}.", member_id=member_id)

    # Restricted members render a permission wall rather than the detail screen.
    if member.status == "Restricted":
        return page(request, "denied.html", member_id=member.member_id)

    return page(request, "member.html", m=member)


@app.get("/healthz")
def healthz():
    return {"ok": True, "sessions": len(SESSIONS)}
