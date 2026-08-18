"""Web implementation of ``Surface``, built on Playwright + the Chrome DevTools
Protocol.

Playwright is used as *transport only* - it launches the browser, gives us a CDP
session, and injects real input. It deliberately does not supply our targeting
vocabulary: there is no CSS selector anywhere in this file's public surface, and
none can reach an artifact. See docs/DECISIONS.md D-004/D-005.

Perception is ``Accessibility.getFullAXTree``, walked per frame so that content
inside the app's iframe shell is observed rather than missed.

Acting is a two-step dance that is the whole point of the design:

    1. resolve the AX node's geometry *now*, via its backend DOM node
    2. deliver real mouse/keyboard input at that geometry

Step 1 happens at action time and its output is thrown away. Coordinates are
therefore never durable state, so they can never leak into a capability
artifact - which is what makes the artifacts survive the theme, zoom, font, and
window-size differences the brief promises across tenants.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from playwright.async_api import Browser, BrowserContext, Page, Playwright, async_playwright

from handshake.surface.types import (
    Action,
    ActionResult,
    ActionType,
    AXNode,
    NodeNotFound,
    Observation,
    Rect,
    Role,
    SurfaceError,
)

# Chromium AX role strings -> our small vocabulary. Anything unmapped becomes
# Role.OTHER with `raw_role` preserved, so information is narrowed, never lost.
_ROLE_MAP: dict[str, Role] = {
    "button": Role.BUTTON,
    "link": Role.LINK,
    "textbox": Role.TEXTBOX,
    "searchbox": Role.TEXTBOX,
    "checkbox": Role.CHECKBOX,
    "radio": Role.RADIO,
    "combobox": Role.COMBOBOX,
    "listbox": Role.LISTBOX,
    "option": Role.OPTION,
    "heading": Role.HEADING,
    "StaticText": Role.TEXT,
    "text": Role.TEXT,
    "paragraph": Role.TEXT,
    "cell": Role.CELL,
    "gridcell": Role.CELL,
    "columnheader": Role.CELL,
    "rowheader": Role.CELL,
    "row": Role.ROW,
    "table": Role.TABLE,
    "grid": Role.TABLE,
    "img": Role.IMAGE,
    "image": Role.IMAGE,
    "dialog": Role.DIALOG,
    "alertdialog": Role.DIALOG,
    "alert": Role.ALERT,
    "form": Role.FORM,
    "group": Role.GROUP,
    "generic": Role.GROUP,
    "RootWebArea": Role.DOCUMENT,
    "Iframe": Role.GROUP,
}

# AX roles that carry no operator-visible meaning and would only add noise to the
# model's context window.
_SKIP_ROLES = {"none", "presentation", "InlineTextBox", "LineBreak"}


def _flat(prop: dict[str, Any] | None) -> str:
    if not prop:
        return ""
    val = prop.get("value")
    return "" if val is None else str(val).strip()


class PlaywrightWebSurface:
    """A live browser page, perceived as accessibility nodes."""

    def __init__(self, page: Page, *, owns: tuple[Any, ...] = ()) -> None:
        self._page = page
        self._owns = owns
        self._cdp: Any | None = None
        # node_id -> backendDOMNodeId for the most recent observation only.
        # Cleared on every observe(), because these handles are cursors into a
        # live screen and go stale the moment the page re-renders.
        self._backend: dict[str, int] = {}

    # ------------------------------------------------------------------ setup

    @classmethod
    async def launch(
        cls,
        *,
        headless: bool = True,
        viewport: tuple[int, int] = (1280, 900),
    ) -> PlaywrightWebSurface:
        pw: Playwright = await async_playwright().start()
        browser: Browser = await pw.chromium.launch(headless=headless)
        context: BrowserContext = await browser.new_context(
            viewport={"width": viewport[0], "height": viewport[1]}
        )
        page: Page = await context.new_page()
        surface = cls(page, owns=(context, browser, pw))
        await surface._ensure_cdp()
        return surface

    async def _ensure_cdp(self) -> Any:
        if self._cdp is None:
            self._cdp = await self._page.context.new_cdp_session(self._page)
            await self._cdp.send("Accessibility.enable")
            await self._cdp.send("DOM.enable")
        return self._cdp

    @property
    def page(self) -> Page:
        """Escape hatch for the session layer (screencast, takeover). Not for
        use by the agent loop, compiler, or replay engine."""
        return self._page

    # ------------------------------------------------------------ perception

    async def observe(self, *, screenshot: bool = True) -> Observation:
        cdp = await self._ensure_cdp()
        self._backend.clear()

        nodes: list[AXNode] = []
        frame_urls: list[str] = []
        frame_map: dict[str, str] = {}
        for frame_id, frame_label, frame_url in await self._frames(cdp):
            nodes.extend(await self._frame_nodes(cdp, frame_id, frame_label))
            if frame_url:
                frame_urls.append(frame_url)
                frame_map[frame_label] = frame_url

        shot: bytes | None = None
        if screenshot:
            try:
                shot = await self._page.screenshot(type="png")
            except Exception:  # pragma: no cover - screenshots are best-effort
                shot = None

        return Observation(
            url=self._page.url,
            title=await self._page.title(),
            nodes=nodes,
            frame_urls=frame_urls,
            frame_map=frame_map,
            screenshot=shot,
            captured_at=time.time(),
        )

    async def _frames(self, cdp: Any) -> list[tuple[str, str, str]]:
        """Every frame in the page, outermost first.

        The app shell puts content in a child document, so an implementation that
        only reads the root frame silently observes an empty screen. That failure
        is quiet and expensive, hence walking the tree explicitly.
        """
        tree = await cdp.send("Page.getFrameTree")
        out: list[tuple[str, str, str]] = []

        def walk(node: dict[str, Any], depth: int) -> None:
            frame = node["frame"]
            label = "main" if depth == 0 else (frame.get("name") or f"frame{len(out)}")
            out.append((frame["id"], label, frame.get("url", "")))
            for child in node.get("childFrames", []) or []:
                walk(child, depth + 1)

        walk(tree["frameTree"], 0)
        return out

    async def _frame_nodes(self, cdp: Any, frame_id: str, frame_label: str) -> list[AXNode]:
        try:
            payload = await cdp.send("Accessibility.getFullAXTree", {"frameId": frame_id})
        except Exception:
            # Older Chromium builds reject the frameId parameter; the root tree
            # is better than nothing.
            if frame_label != "main":
                return []
            payload = await cdp.send("Accessibility.getFullAXTree")

        raw = payload.get("nodes", []) or []
        by_id = {n["nodeId"]: n for n in raw}
        parent: dict[str, str] = {}
        for n in raw:
            for child in n.get("childIds", []) or []:
                parent[child] = n["nodeId"]

        out: list[AXNode] = []
        for n in raw:
            if n.get("ignored"):
                continue
            raw_role = _flat(n.get("role"))
            if raw_role in _SKIP_ROLES:
                continue

            role = _ROLE_MAP.get(raw_role, Role.OTHER)
            name = _flat(n.get("name"))
            value = _flat(n.get("value")) or None

            props = {
                p["name"]: p.get("value", {}).get("value")
                for p in (n.get("properties") or [])
            }
            # A node with no name, no value and no interactive role is scenery.
            if role in (Role.OTHER, Role.GROUP) and not name and not value:
                continue

            node_id = f"{frame_label}:{n['nodeId']}"
            if (backend := n.get("backendDOMNodeId")) is not None:
                self._backend[node_id] = backend

            out.append(
                AXNode(
                    node_id=node_id,
                    role=role,
                    name=name,
                    value=value,
                    raw_role=raw_role,
                    frame=frame_label,
                    path=self._ax_path(n["nodeId"], by_id, parent),
                    disabled=bool(props.get("disabled")),
                    focused=bool(props.get("focused")),
                    attrs={k: str(v) for k, v in props.items() if v is not None},
                )
            )
        return out

    def _ax_path(
        self, node_id: str, by_id: dict[str, Any], parent: dict[str, str]
    ) -> str:
        """A structural path derived from the accessibility tree itself.

        Deliberately *not* a DOM/XPath path: a DOM path cannot be produced on a
        desktop surface, and this system's whole claim is that the recorded flow
        does not know what kind of surface it came from. An AX path (
        ``document/table[1]/row[3]/cell[2]/textbox[1]``) is expressible on every
        surface we care about.

        This is the lowest-confidence locator strategy - it is the one that still
        works when a control has no accessible name at all, which on the mock
        app's search form is exactly the case.
        """
        chain: list[str] = []
        cur: str | None = node_id
        guard = 0
        while cur is not None and guard < 64:
            guard += 1
            node = by_id.get(cur)
            if node is None:
                break
            role = _flat(node.get("role")) or "node"
            par = parent.get(cur)
            index = 1
            if par and (siblings := by_id.get(par, {}).get("childIds")):
                same = [s for s in siblings if _flat(by_id.get(s, {}).get("role")) == role]
                if cur in same:
                    index = same.index(cur) + 1
            chain.append(f"{role}[{index}]")
            cur = par
        return "/".join(reversed(chain))

    # ---------------------------------------------------------------- acting

    async def act(self, action: Action) -> ActionResult:
        try:
            match action.type:
                case ActionType.NAVIGATE:
                    if not action.url:
                        raise SurfaceError("navigate requires a url")
                    await self._page.goto(action.url, wait_until="domcontentloaded")
                    return ActionResult(ok=True, action=action)

                case ActionType.CLICK:
                    await self._click(self._require_node(action))
                    return ActionResult(ok=True, action=action)

                case ActionType.TYPE:
                    await self._type(self._require_node(action), action.value or "")
                    return ActionResult(ok=True, action=action)

                case ActionType.SELECT:
                    await self._select(self._require_node(action), action.value or "")
                    return ActionResult(ok=True, action=action)

                case ActionType.READ:
                    text = await self._read(self._require_node(action))
                    return ActionResult(ok=True, action=action, extracted=text)

                case ActionType.WAIT_FOR:
                    await asyncio.sleep(min(float(action.value or 0.5), 5.0))
                    return ActionResult(ok=True, action=action)

                case ActionType.FINISH:
                    return ActionResult(ok=True, action=action)

            raise SurfaceError(f"unsupported action {action.type}")
        except NodeNotFound as exc:
            return ActionResult(ok=False, action=action, error=str(exc))
        except Exception as exc:  # surfaced to the caller, never swallowed
            return ActionResult(ok=False, action=action, error=f"{type(exc).__name__}: {exc}")

    def resolve_node_id(self, node_id: str | None) -> str | None:
        """Map a caller-supplied node id onto one we actually handed out.

        Models routinely drop the frame prefix, passing "29" for "main:29". An
        unambiguous suffix match is the node the model meant - these ids are
        cursors we issued this turn, not a namespace - so accepting it turns a
        failed step into a successful one. An ambiguous match still fails.

        This lives on the surface and is used by *every* caller, including the
        loop's own bookkeeping. Resolving in two places is how a step ends up
        succeeding on the screen while being recorded with no target at all - 
        which is exactly what happened before this existed.
        """
        if not node_id:
            return None
        if node_id in self._backend:
            return node_id
        candidates = [
            known for known in self._backend if known.rsplit(":", 1)[-1] == node_id
        ]
        return candidates[0] if len(candidates) == 1 else None

    def _require_node(self, action: Action) -> str:
        if not action.node_id:
            raise SurfaceError(f"{action.type} requires a node_id")
        resolved = self.resolve_node_id(action.node_id)
        if resolved is None:
            raise NodeNotFound(action.node_id)
        return resolved

    async def _geometry(self, node_id: str) -> Rect:
        """Resolve a node's on-screen box *right now*.

        The returned rect is used immediately and discarded. Nothing persists it.
        """
        cdp = await self._ensure_cdp()
        backend = self._backend[node_id]
        try:
            await cdp.send("DOM.scrollIntoViewIfNeeded", {"backendNodeId": backend})
        except Exception:
            pass  # non-fatal: element may already be in view or be zero-sized

        box = await cdp.send("DOM.getBoxModel", {"backendNodeId": backend})
        quad = box["model"]["border"]
        xs, ys = quad[0::2], quad[1::2]
        return Rect(x=min(xs), y=min(ys), width=max(xs) - min(xs), height=max(ys) - min(ys))

    async def _click(self, node_id: str) -> None:
        rect = await self._geometry(node_id)
        if rect.width <= 0 or rect.height <= 0:
            raise SurfaceError(f"node {node_id} has no clickable area")
        x, y = rect.center
        await self._page.mouse.click(x, y)
        await self._settle()

    async def _type(self, node_id: str, text: str) -> None:
        rect = await self._geometry(node_id)
        x, y = rect.center

        # Triple-click selects the field's existing contents, so the subsequent
        # keystrokes replace rather than append.
        #
        # This matters more than it looks. Legacy forms round-trip the previous
        # value back into the field, and this one carries maxlength="5". If the
        # selection silently fails, the appended characters are dropped by the
        # length cap and the field keeps its OLD value - so the bug presents as
        # "the parameter was ignored", not as "the text doubled". A replay would
        # then confidently look up the wrong member. Found by the test suite;
        # a modifier-key select (Ctrl/Cmd+A) proved unreliable here.
        await self._page.mouse.click(x, y, click_count=3)
        await self._page.keyboard.press("Delete")
        await self._page.keyboard.type(text, delay=12)

    async def _select(self, node_id: str, value: str) -> None:
        """Choose an option in a dropdown, targeting the *combobox*.

        Not the option. A closed ``<select>`` renders no box for its options, so
        resolving one yields "Could not compute box model" - which reads as a
        broken locator when the real problem is that the target was never
        clickable. Found exactly that way during a discovery run.

        Uses the DOM select API rather than synthetic keystrokes: typing to
        match an option is locale- and prefix-sensitive, and a wrong match here
        silently opens the wrong product.
        """
        cdp = await self._ensure_cdp()
        backend = self._backend[node_id]
        resolved = await cdp.send("DOM.resolveNode", {"backendNodeId": backend})
        object_id = resolved["object"]["objectId"]

        outcome = await cdp.send(
            "Runtime.callFunctionOn",
            {
                "objectId": object_id,
                "returnByValue": True,
                "functionDeclaration": """
                function (wanted) {
                  const want = String(wanted).trim().toLowerCase();
                  for (const opt of this.options || []) {
                    const label = (opt.label || opt.text || '').trim().toLowerCase();
                    if (label === want || opt.value.trim().toLowerCase() === want) {
                      this.value = opt.value;
                      this.dispatchEvent(new Event('input',  {bubbles: true}));
                      this.dispatchEvent(new Event('change', {bubbles: true}));
                      return opt.value;
                    }
                  }
                  return null;
                }""",
                "arguments": [{"value": value}],
            },
        )
        if outcome.get("result", {}).get("value") is None:
            raise SurfaceError(f"no option matching {value!r} in {node_id}")
        await self._settle()

    async def _read(self, node_id: str) -> str:
        """Read a node's text.

        Re-observes rather than trusting a cached value: the caller may be
        reading a node whose content changed since the last observation, and a
        stale read is worse than a slow one.
        """
        obs = await self.observe(screenshot=False)
        node = obs.by_id(node_id)
        if node is None:
            raise NodeNotFound(node_id)
        return node.value or node.name

    async def _settle(self) -> None:
        """Best-effort quiescence after an action that may navigate.

        Waits for ``load`` rather than ``domcontentloaded`` deliberately: the app
        shell puts its content in child frames, and ``domcontentloaded`` fires on
        the parent before those frames exist. Observing in that window yields a
        page with no controls on it - which reads as "the element vanished"
        rather than "you looked too early", and is a genuinely confusing failure
        to debug. This is a real defect found by the test suite, not a
        theoretical one.
        """
        try:
            await self._page.wait_for_load_state("load", timeout=8000)
        except Exception:
            pass

    async def wait_until(
        self,
        predicate: Any,
        *,
        timeout_s: float = 8.0,
        poll_s: float = 0.15,
    ) -> Observation | None:
        """Poll observations until ``predicate(observation)`` holds.

        The single waiting primitive. Replay uses it for every step's
        post-condition, which is what keeps waits tied to an observable fact
        rather than to a sleep - arbitrary sleeps are the usual reason
        "deterministic" replay is quietly flaky.
        """
        deadline = time.monotonic() + timeout_s
        while True:
            obs = await self.observe(screenshot=False)
            if predicate(obs):
                return obs
            if time.monotonic() >= deadline:
                return None
            await asyncio.sleep(poll_s)

    # ---------------------------------------------------------------- teardown

    async def close(self) -> None:
        for owned in self._owns:
            try:
                closer = getattr(owned, "close", None) or getattr(owned, "stop", None)
                if closer:
                    await closer()
            except Exception:  # pragma: no cover
                pass
