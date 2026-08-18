"""The operator console.

Brief section 3.6 is explicit that a full co-browsing console is out of scope and that
the console may be mocked, *"but make the handoff mechanism and the
control-transfer model real and well-reasoned."* So the spend goes into the
mechanism and the UI stays deliberately ugly.

**What is real.** The operator drives the *same live browser session* the
automation was using. Frames arrive over CDP ``Page.startScreencast`` and clicks
and keystrokes go back through ``Input.dispatchMouseEvent`` /
``dispatchKeyEvent`` - the same input channel the agent uses. There is no second
browser, no re-navigation, and no attempt to reconstruct state: the operator
lands on precisely the screen that defeated the automation, cookies, scroll
position and all. Every action is gated on the session's ownership state, and
every action is recorded against the accessibility node under the pointer.

**What is mocked, and stated as such.** Operator authentication, paging, the
on-call rotation, queue priority, and multi-operator arbitration. Those are an
operations product, not a control-transfer model.

The alternatives considered and rejected: a headed browser on the automation
host is simpler but is not a handoff - it only works if the operator is sitting
at that machine, which no bank ops team is; noVNC in a container is the
production answer and far too heavy for this budget. CDP screencast is a few
hundred lines and is genuinely remote.
"""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any

from fastapi import APIRouter, FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse

from handshake.session.interventions import INTERVENTIONS, InterventionStatus
from handshake.session.registry import REGISTRY, ControlOwner, HumanAction

router = APIRouter()


# ------------------------------------------------------------------ listing


@router.get("/operator", response_class=HTMLResponse)
def index() -> str:
    rows = []
    for item in INTERVENTIONS.all():
        session = REGISTRY.get(item.session_id)
        owner = session.owner.value if session else " - "
        live = "" if session else " <i>(session gone)</i>"
        rows.append(
            f"<tr><td><code>{item.id}</code></td>"
            f"<td>{item.reason.value}</td>"
            f"<td>{item.capability_id or ' - '}</td>"
            f"<td>{item.step_id or ' - '}</td>"
            f"<td>{item.status.value}</td><td>{owner}{live}</td>"
            f"<td>{'<a href=\"/operator/' + item.id + '\">take control</a>' if session else ''}</td>"
            f"</tr>"
        )
    body = "".join(rows) or "<tr><td colspan=7><i>no interventions</i></td></tr>"
    return f"""<!doctype html><meta charset=utf-8>
<title>Operator - interventions</title>
<style>
 body{{font:13px/1.5 -apple-system,Segoe UI,sans-serif;margin:24px;color:#111}}
 table{{border-collapse:collapse;width:100%}} td,th{{border:1px solid #ddd;padding:6px 10px;text-align:left}}
 th{{background:#f4f4f4}} code{{font-size:12px}}
 .note{{color:#666;margin:12px 0 20px}}
</style>
<h2>Interventions</h2>
<p class=note>Automation stopped and asked for a person. Taking control attaches
you to the <b>same live session</b> - not a fresh one.</p>
<table><tr><th>id</th><th>reason</th><th>capability</th><th>step</th>
<th>status</th><th>session owner</th><th></th></tr>{body}</table>"""


@router.get("/operator/api/interventions")
def api_interventions() -> JSONResponse:
    return JSONResponse([i.to_json() for i in INTERVENTIONS.all()])


# ------------------------------------------------------------------ takeover


@router.get("/operator/{intervention_id}", response_class=HTMLResponse)
def takeover(intervention_id: str) -> HTMLResponse:
    item = INTERVENTIONS.get(intervention_id)
    if item is None:
        return HTMLResponse("<h2>no such intervention</h2>", status_code=404)
    session = REGISTRY.get(item.session_id)
    if session is None:
        return HTMLResponse("<h2>session is gone; nothing to take over</h2>", status_code=410)

    controls = "".join(f"<li>{c}</li>" for c in item.screen.get("controls", [])[:12])
    return HTMLResponse(f"""<!doctype html><meta charset=utf-8>
<title>Takeover - {item.id}</title>
<style>
 body{{font:13px/1.5 -apple-system,Segoe UI,sans-serif;margin:16px;color:#111}}
 #wrap{{display:flex;gap:16px;align-items:flex-start}}
 #screen{{border:2px solid #333;cursor:crosshair;background:#000}}
 #side{{width:340px}} .k{{color:#666}} pre{{white-space:pre-wrap;font-size:12px}}
 button{{font:13px inherit;padding:6px 14px;margin-right:8px}}
 #status{{padding:6px 10px;background:#eee;margin-bottom:10px}}
 ul{{padding-left:18px;margin:4px 0}}
</style>
<h3>Intervention {item.id} <span class=k> - {item.reason.value}</span></h3>
<div id=status>connecting...</div>
<div id=wrap>
  <canvas id=screen width=1280 height=900 style="width:820px;height:576px"></canvas>
  <div id=side>
    <p><span class=k>capability</span><br><code>{item.capability_id or ' - '}</code></p>
    <p><span class=k>goal</span><br>{item.goal or ' - '}</p>
    <p><span class=k>stopped at</span><br><code>{item.step_id or ' - '}</code></p>
    <p><span class=k>expected</span><br><pre>{item.expected or ' - '}</pre></p>
    <p><span class=k>observed</span><br><pre>{item.observed or ' - '}</pre></p>
    <p><span class=k>controls on screen</span><ul>{controls or '<li> - </li>'}</ul></p>
    <button id=hand>hand back to automation</button>
    <p class=k id=log></p>
  </div>
</div>
<script>
const cv = document.getElementById('screen'), ctx = cv.getContext('2d');
const status = document.getElementById('status'), log = document.getElementById('log');
const ws = new WebSocket(`ws://${{location.host}}/operator/{item.id}/ws`);
let acted = 0;

ws.onopen  = () => status.textContent = 'you have control of the live session';
ws.onclose = () => status.textContent = 'disconnected';
ws.onmessage = (ev) => {{
  const msg = JSON.parse(ev.data);
  if (msg.type === 'frame') {{
    const img = new Image();
    img.onload = () => {{ cv.width = img.width; cv.height = img.height; ctx.drawImage(img, 0, 0); }};
    img.src = 'data:image/png;base64,' + msg.data;
  }} else if (msg.type === 'ack') {{
    log.textContent = `${{++acted}} action(s) recorded - last: ${{msg.detail}}`;
  }} else if (msg.type === 'status') {{
    status.textContent = msg.detail;
  }}
}};

// Map click position on the canvas back to page coordinates.
function toPage(e) {{
  const r = cv.getBoundingClientRect();
  return {{ x: (e.clientX - r.left) * (cv.width / r.width),
           y: (e.clientY - r.top)  * (cv.height / r.height) }};
}}
cv.addEventListener('click', e => ws.send(JSON.stringify({{type:'click', ...toPage(e)}})));
window.addEventListener('keydown', e => {{
  if (e.target.tagName === 'BUTTON') return;
  ws.send(JSON.stringify({{type:'key', key:e.key}}));
  if (e.key !== 'F5') e.preventDefault();
}});
document.getElementById('hand').onclick = () => {{
  ws.send(JSON.stringify({{type:'handback'}}));
  status.textContent = 'handing back...';
}};
</script>""")


# ---------------------------------------------------------------- websocket


@router.websocket("/operator/{intervention_id}/ws")
async def operator_ws(ws: WebSocket, intervention_id: str) -> None:
    await ws.accept()

    item = INTERVENTIONS.get(intervention_id)
    session = REGISTRY.get(item.session_id) if item else None
    if item is None or session is None:
        await ws.send_json({"type": "status", "detail": "session is gone"})
        await ws.close()
        return

    # Claim control. The state machine refuses if the session is not waiting for
    # a human, which is what stops two operators fighting over one screen.
    try:
        session.attach_human(operator="operator")
    except Exception as exc:
        await ws.send_json({"type": "status", "detail": f"cannot take control: {exc}"})
        await ws.close()
        return

    item.status = InterventionStatus.IN_PROGRESS
    item.operator = "operator"
    INTERVENTIONS.update(item)

    cdp = await session.surface._ensure_cdp()  # noqa: SLF001 - console owns this seam
    stop = asyncio.Event()

    async def pump_frames() -> None:
        """Stream the live screen to the operator.

        Screencast rather than periodic screenshots: the operator needs to see
        the result of their own click immediately, and a poll loop makes the
        session feel broken at exactly the moment someone is trying to rescue it.
        """
        queue: asyncio.Queue[str] = asyncio.Queue(maxsize=4)

        def on_frame(params: dict[str, Any]) -> None:
            try:
                queue.put_nowait(params["data"])
            except asyncio.QueueFull:
                pass  # drop frames rather than lag behind the operator
            asyncio.create_task(
                cdp.send("Page.screencastFrameAck", {"sessionId": params["sessionId"]})
            )

        cdp.on("Page.screencastFrame", on_frame)
        await cdp.send(
            "Page.startScreencast",
            {"format": "png", "quality": 70, "everyNthFrame": 1},
        )
        try:
            while not stop.is_set():
                try:
                    data = await asyncio.wait_for(queue.get(), timeout=0.5)
                except TimeoutError:
                    continue
                await ws.send_json({"type": "frame", "data": data})
        finally:
            with contextlib.suppress(Exception):
                await cdp.send("Page.stopScreencast")

    frames = asyncio.create_task(pump_frames())

    try:
        while True:
            msg = await ws.receive_json()
            kind = msg.get("type")

            if kind == "handback":
                await _handback(ws, session, item)
                break

            # Gate every operator action on ownership, exactly as the agent is
            # gated. The rule is symmetric or it is not a rule.
            session.require(ControlOwner.HUMAN)

            if kind == "click":
                detail = await _human_click(session, float(msg["x"]), float(msg["y"]))
            elif kind == "key":
                detail = await _human_key(session, str(msg.get("key", "")))
            else:
                detail = f"ignored {kind!r}"

            await ws.send_json({"type": "ack", "detail": detail})
    except WebSocketDisconnect:
        # The operator vanished. Control stays with them rather than silently
        # returning to the agent - an automation that resumes on a screen a
        # half-finished manual edit left behind is worse than one that waits.
        session.history.append((0.0, "human-disconnected", "websocket closed"))
    finally:
        stop.set()
        frames.cancel()


async def _handback(ws: WebSocket, session, item) -> None:
    """Return control to automation, after it has re-observed the screen."""
    session.begin_handback()
    await ws.send_json({"type": "status", "detail": "re-observing the screen..."})

    # The human has almost certainly changed things. Automation gets the current
    # screen, not the one it left.
    observation = await session.surface.observe(screenshot=False)
    session.complete_handback()

    item.status = InterventionStatus.RESOLVED
    item.resolution_note = (
        f"{len(session.human_actions)} human action(s); "
        f"handed back at {observation.url}"
    )
    INTERVENTIONS.update(item)

    await ws.send_json(
        {"type": "status", "detail": f"handed back - automation resumed at {observation.url}"}
    )


async def _human_click(session, x: float, y: float) -> str:
    """Deliver a real click, and record it against the node underneath.

    Recording the *node* rather than the coordinate is what makes the human's
    work reviewable in the same terms as the agent's - and what would let a
    human-assisted run be promoted into an artifact, since a coordinate could
    never be.
    """
    await session.surface.page.mouse.click(x, y)
    observation = await session.surface.observe(screenshot=False)

    hit = ""
    for candidate in observation.interactive():
        if candidate.rect and _within(candidate.rect, x, y):
            hit = candidate.describe()
            break

    action = HumanAction(kind="click", target=hit or f"({x:.0f},{y:.0f})", detail=observation.url)
    session.record_human_action(action)
    return action.target


async def _human_key(session, key: str) -> str:
    if len(key) == 1:
        await session.surface.page.keyboard.type(key)
    else:
        await session.surface.page.keyboard.press(key)
    session.record_human_action(HumanAction(kind="key", target=key))
    return f"key {key}"


def _within(rect, x: float, y: float) -> bool:
    return rect.x <= x <= rect.x + rect.width and rect.y <= y <= rect.y + rect.height


def make_console() -> FastAPI:
    app = FastAPI(title="Handshake Operator Console", docs_url=None, redoc_url=None)
    app.include_router(router)
    return app
