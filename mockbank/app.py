"""MockBank - a stand-in for a legacy core-banking back-office screen set.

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

from decimal import Decimal

from mockbank.data import (
    PRODUCTS,
    all_postings,
    find_member,
    open_subaccount,
    postings_for,
    reset_postings,
)
from mockbank.faults import FAULTS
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


# ------------------------------------------------------- fault injection


@app.get("/_admin/fault")
def read_faults():
    return {
        "expire_session": FAULTS.expire_session,
        "interstitial": FAULTS.interstitial,
        "app_error": FAULTS.app_error,
        "transient": FAULTS.transient,
        "slow_ms": FAULTS.slow_ms,
        "fired": FAULTS.fired,
    }


@app.post("/_admin/fault")
def arm_fault(
    expire_session: bool = False,
    interstitial: bool = False,
    app_error: bool = False,
    transient: bool = False,
    slow_ms: int = 0,
    once: bool = True,
):
    """Arm a fault. Test-only; a real core has no such endpoint.

    Exists so that "replay survives a session expiry" is a property something
    can verify, rather than a claim in a document.
    """
    FAULTS.expire_session = expire_session
    FAULTS.interstitial = interstitial
    FAULTS.app_error = app_error
    FAULTS.transient = transient
    FAULTS.slow_ms = slow_ms
    FAULTS.once = once
    return read_faults() | {"armed": True}


@app.post("/_admin/fault/clear")
def clear_faults():
    fired = list(FAULTS.fired)
    FAULTS.clear()
    return {"cleared": True, "fired": fired}


def apply_faults(request: Request, sid: str | None) -> HTMLResponse | None:
    """Fire any armed fault. Returns a response to send instead, or None.

    Ordered so the more disruptive faults win: a session that has expired should
    not also render an interstitial.
    """
    if (delay := FAULTS.take_slow()) > 0:
        time.sleep(delay / 1000)

    if FAULTS.take("expire_session"):
        SESSIONS.pop(sid or "", None)
        return login_redirect()

    if FAULTS.take("app_error"):
        return page(request, "apperror.html")

    if FAULTS.take("transient"):
        return page(request, "transient.html")

    if FAULTS.take("interstitial"):
        return page(request, "interstitial.html", back=str(request.url.path))

    return None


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
    # Any non-empty credentials work. This is a mock; see brief section 9 - never use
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
    if (faulted := apply_faults(request, mbsessionid)) is not None:
        return faulted
    if not current_session(mbsessionid):
        return login_redirect()
    return page(request, "search.html", error=None, member_id="")


@app.post("/search", response_class=HTMLResponse)
def search_submit(
    request: Request,
    member_number: str = Form(default=""),
    mbsessionid: SidCookie = None,
):
    if (faulted := apply_faults(request, mbsessionid)) is not None:
        return faulted
    if not current_session(mbsessionid):
        return login_redirect()

    raw = (member_number or "").strip()

    # Validation error - a legitimate business outcome, not a crash.
    if not raw.isdigit() or len(raw) != 5:
        return page(
            request,
            "search.html",
            error="Member number must be exactly 5 digits.",
            member_id=raw,
        )

    member = find_member(raw)
    if member is None:
        # "Record not found" - also a business outcome the caller must be told about.
        return page(request, "search.html", error=f"No member found for {raw}.", member_id=raw)

    return RedirectResponse(f"/member/{member.member_id}", status_code=303)


@app.get("/member/{member_id}", response_class=HTMLResponse)
def member_detail(
    request: Request,
    member_id: str,
    mbsessionid: SidCookie = None,
):
    if (faulted := apply_faults(request, mbsessionid)) is not None:
        return faulted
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


# ------------------------------------------------------- sub-account opening
#
# The write path. Three screens -- form, confirmation, posted -- because that is
# how back-office systems gate a state change, and because a confirmation screen
# is precisely the control an automation must not press on its own.


@app.get("/member/{member_id}/subaccount/new", response_class=HTMLResponse)
def subaccount_form(
    request: Request, member_id: str, mbsessionid: SidCookie = None, error: str = ""
):
    if (faulted := apply_faults(request, mbsessionid)) is not None:
        return faulted
    if not current_session(mbsessionid):
        return login_redirect()
    member = find_member(member_id)
    if member is None:
        return page(request, "search.html", error=f"No member found for {member_id}.",
                    member_id=member_id)
    return page(request, "subaccount_new.html", m=member, products=PRODUCTS, error=error)


@app.post("/member/{member_id}/subaccount/review", response_class=HTMLResponse)
def subaccount_review(
    request: Request,
    member_id: str,
    product: str = Form(default=""),
    deposit: str = Form(default=""),
    mbsessionid: SidCookie = None,
):
    if (faulted := apply_faults(request, mbsessionid)) is not None:
        return faulted
    if not current_session(mbsessionid):
        return login_redirect()

    member = find_member(member_id)
    if member is None:
        return page(request, "search.html", error=f"No member found for {member_id}.",
                    member_id=member_id)
    if product not in PRODUCTS:
        return page(request, "subaccount_new.html", m=member, products=PRODUCTS,
                    error="Select a product type.")
    try:
        amount = Decimal(deposit or "0")
        if amount < 0:
            raise ValueError
    except (ValueError, ArithmeticError):
        return page(request, "subaccount_new.html", m=member, products=PRODUCTS,
                    error="Initial deposit must be a non-negative amount.")

    return page(request, "subaccount_review.html", m=member, product=product,
                product_name=PRODUCTS[product], deposit=f"{amount:.2f}")


@app.post("/member/{member_id}/subaccount/post", response_class=HTMLResponse)
def subaccount_post(
    request: Request,
    member_id: str,
    product: str = Form(default=""),
    deposit: str = Form(default=""),
    mbsessionid: SidCookie = None,
):
    """Actually open the account. Irreversible, and not idempotent."""
    if (faulted := apply_faults(request, mbsessionid)) is not None:
        return faulted
    if not current_session(mbsessionid):
        return login_redirect()

    member = find_member(member_id)
    if member is None or product not in PRODUCTS:
        return page(request, "search.html", error="Unable to post.", member_id=member_id)

    confirmation = open_subaccount(member, product, deposit)
    return page(request, "subaccount_posted.html", m=member, confirmation=confirmation,
                product_name=PRODUCTS[product],
                posted_count=len(postings_for(member.member_id)))


@app.get("/_admin/postings")
def read_postings():
    """Test-only view of what was actually committed.

    Exists so a double-post is *observable* rather than inferred. Asserting on
    the core's journal is the only way to prove that a run which stopped at an
    irreversible step really did commit nothing.
    """
    return {"postings": all_postings()}


@app.post("/_admin/postings/clear")
def clear_postings():
    return {"cleared": reset_postings()}
