"""The LLM-driven discovery loop (brief section 3.1).

observe → decide → act, until the goal is met or a stopping condition fires.

Three choices worth defending:

**The action space is ours, not the provider's built-in computer-use tool.**
A screenshot+coordinates tool would work here - this key even has access to
one - but the actions it produces are not recordable: a coordinate is not a
durable way to identify a control (docs/DECISIONS.md D-004). Every tool below
targets an accessibility node, so every action the model takes is recordable by
construction. That is the whole reason discovery can become an artifact at all.

**The loop is hand-written rather than delegated to an SDK tool runner.** Every
action has to pass the policy chokepoint, be classified for risk, be recorded
into the trace, and count against a step budget. Owning the loop makes those
four things one obvious sequence instead of four callbacks.

**The model never sees raw screen text.** Observations are redacted on the way
into the prompt, not on the way out to disk (see ``handshake.policy.redaction``).
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass

from handshake.discovery.trace import StepOutcome, Trace, TraceStatus, TraceStep
from handshake.evidence.recorder import RunRecorder
from handshake.llm.base import Completion, LLMClient, ToolSpec, Turn
from handshake.policy.engine import Decision, PolicyEngine
from handshake.policy.redaction import scrub, scrub_value
from handshake.surface.playwright_surface import PlaywrightWebSurface
from handshake.surface.types import Action, ActionType, AXNode, Observation, Role

SYSTEM_PROMPT = """\
You drive a legacy bank back-office web application on behalf of an operator.

You perceive the screen as a list of accessibility nodes. Each has an id, a role,
an accessible name, and sometimes a value. You act by calling tools that target a
node id from the MOST RECENT observation. Node ids change every time the screen
re-renders, so never reuse an id from an earlier observation.

Important properties of this application:
- Many inputs have NO accessible name, because their label sits in a neighbouring
  table cell rather than being attached to the field. Use the surrounding text
  and the node order to work out what a nameless textbox is for.
- Content lives inside a nested frame. That is normal; act on nodes wherever they
  appear.
- Dropdowns must be operated with select_option on the COMBOBOX node. Clicking an
  option node will fail: a closed dropdown does not render its options.
- Errors, "record not found", and permission walls all render as ordinary pages.
  Read the screen text to tell success from failure - do not assume an action
  worked because it did not raise.

Work one step at a time. Call exactly one tool per turn. Before each action, say
briefly why you are taking it. When the goal is achieved, call finish() with the
values you were asked to read. If you become stuck - the same screen twice with
no progress, or a control you cannot find - call finish() with success=false and
explain what blocked you rather than guessing.
"""

TOOLS: list[ToolSpec] = [
    ToolSpec(
        name="observe",
        description="Re-read the current screen. Returns the accessibility nodes now present.",
        parameters={"type": "object", "properties": {}},
    ),
    ToolSpec(
        name="click",
        description="Click a control (button, link, checkbox) by node id.",
        parameters={
            "type": "object",
            "properties": {
                "node_id": {"type": "string", "description": "id from the latest observation"},
                "reason": {"type": "string", "description": "why this control"},
            },
            "required": ["node_id", "reason"],
        },
    ),
    ToolSpec(
        name="type_text",
        description="Type into a textbox by node id. Replaces any existing value.",
        parameters={
            "type": "object",
            "properties": {
                "node_id": {"type": "string"},
                "text": {"type": "string"},
                "reason": {"type": "string"},
            },
            "required": ["node_id", "text", "reason"],
        },
    ),
    ToolSpec(
        name="select_option",
        description=(
            "Choose an option in a dropdown. Target the dropdown (combobox) node, "
            "not the option node - a closed dropdown's options cannot be clicked."
        ),
        parameters={
            "type": "object",
            "properties": {
                "node_id": {"type": "string", "description": "the combobox node id"},
                "option": {"type": "string", "description": "the option's visible label"},
                "reason": {"type": "string"},
            },
            "required": ["node_id", "option", "reason"],
        },
    ),
    ToolSpec(
        name="read_value",
        description="Read the text of a node, for a value the goal asks you to return.",
        parameters={
            "type": "object",
            "properties": {
                "node_id": {"type": "string"},
                "output_name": {
                    "type": "string",
                    "description": "what this value is called, e.g. savings_balance",
                },
            },
            "required": ["node_id", "output_name"],
        },
    ),
    ToolSpec(
        name="finish",
        description="End the run. Call when the goal is met, or when you are stuck.",
        parameters={
            "type": "object",
            "properties": {
                "success": {"type": "boolean"},
                "summary": {"type": "string"},
            },
            "required": ["success", "summary"],
        },
    ),
]


@dataclass(slots=True)
class DiscoveryLimits:
    max_steps: int = 24
    timeout_s: float = 240.0
    # Two identical screens in a row with no successful action means the model is
    # circling. Cheaper to stop and escalate than to burn the step budget.
    stall_limit: int = 3


def render_observation(obs: Observation, *, limit: int = 60) -> str:
    """Redacted, compact screen rendering for the model.

    Interactive nodes first - they are what the model can act on - then enough
    surrounding text to read labels and outcomes. Truncated, because a full AX
    dump of a table-heavy screen is mostly noise and crowds out the goal.
    """
    lines = [f"URL: {obs.url}", f"TITLE: {obs.title}", "", "CONTROLS:"]
    for node in obs.interactive()[:limit]:
        name, _ = scrub_value(node.name, node.name)
        value, _ = scrub_value(node.name, node.value or "")
        bits = [f"  [{node.node_id}] {node.role.value}"]
        if name:
            bits.append(f'"{name}"')
        if value:
            bits.append(f"= {value!r}")
        if node.frame != "main":
            bits.append(f"(frame {node.frame})")
        lines.append(" ".join(bits))

    lines.append("")
    lines.append("SCREEN TEXT:")
    seen: set[str] = set()
    for node in obs.text_nodes():
        text = node.name.strip()
        if not text or text in seen or len(text) > 120:
            continue
        seen.add(text)
        safe, _ = scrub(text)
        lines.append(f"  [{node.node_id}] {safe}")
        if len(seen) >= limit:
            break
    return "\n".join(lines)


class DiscoveryRun:
    def __init__(
        self,
        *,
        surface: PlaywrightWebSurface,
        llm: LLMClient,
        policy: PolicyEngine,
        recorder: RunRecorder,
        limits: DiscoveryLimits | None = None,
    ) -> None:
        self.surface = surface
        self.llm = llm
        self.policy = policy
        self.recorder = recorder
        self.limits = limits or DiscoveryLimits()

    async def run(self, *, goal: str, target_url: str) -> Trace:
        trace = Trace(run_id=self.recorder.run_id, goal=goal, target_url=target_url)
        self.recorder.event("discovery.goal", goal=goal, target_url=target_url)

        await self.surface.act(Action(type=ActionType.NAVIGATE, url=target_url))
        obs = await self.surface.observe()

        turns: list[Turn] = [
            Turn(role="user", text=f"GOAL: {goal}\n\n{render_observation(obs)}")
        ]
        deadline = time.monotonic() + self.limits.timeout_s
        stalled = 0
        last_signature = ""

        for index in range(self.limits.max_steps):
            # Exclude time the provider made us wait. The budget is for the
            # agent's own progress; rate-limit sleeps are not the agent failing.
            waited = float(getattr(self.llm, "waited_s", 0.0))
            if time.monotonic() > deadline + waited:
                trace.status = TraceStatus.TIMEOUT
                self.recorder.event("discovery.timeout", provider_wait_s=round(waited, 1))
                break

            completion = await self._decide(turns, trace)
            if completion is None:
                trace.status = TraceStatus.ERROR
                break

            if not completion.calls:
                # No tool call and no finish: the model is talking, not acting.
                stalled += 1
                turns.append(
                    Turn(role="model", text=completion.text, raw_parts=completion.raw_parts)
                )
                turns.append(
                    Turn(role="user", text="Call exactly one tool. Do not reply with prose.")
                )
                if stalled >= self.limits.stall_limit:
                    trace.status = TraceStatus.DEAD_END
                    break
                continue

            call = completion.calls[0]
            # Verbatim echo - see Turn.raw_parts.
            turns.append(
                Turn(
                    role="model",
                    text=completion.text,
                    calls=[call],
                    raw_parts=completion.raw_parts,
                )
            )

            if call.name == "finish":
                ok = bool(call.args.get("success"))
                trace.summary = str(call.args.get("summary", ""))[:2000]
                trace.status = TraceStatus.COMPLETED if ok else TraceStatus.DEAD_END
                self.recorder.event("discovery.finish", success=ok, summary=trace.summary)
                break

            step, obs = await self._execute(index, call, obs, trace)
            trace.steps.append(step)

            # Progress must be measured across *every* document on screen. The
            # top-level URL of an iframe shell is always "/shell", so a signature
            # built from it alone reports "no progress" for a run that is
            # navigating perfectly well inside the content frame - the loop then
            # kills itself three turns after reaching the screen it was asked
            # for. Same class of bug as the route-matching one in the policy
            # engine, and it survived there because nothing exercised a
            # multi-screen flow until the write capability did.
            signature = "|".join(obs.routes()) + f"|{len(obs.nodes)}"
            stalled = stalled + 1 if signature == last_signature else 0
            last_signature = signature
            if stalled >= self.limits.stall_limit:
                trace.status = TraceStatus.DEAD_END
                self.recorder.event("discovery.stalled", signature=signature)
                break
            if step.outcome is StepOutcome.ESCALATED:
                trace.status = TraceStatus.ESCALATED
                break

            turns.append(
                Turn(
                    role="tool",
                    tool_results=[
                        (
                            call.name,
                            {
                                "outcome": step.outcome.value,
                                "error": step.error,
                                "extracted": step.extracted,
                                "screen": render_observation(obs),
                            },
                        )
                    ],
                )
            )
        else:
            trace.status = TraceStatus.MAX_STEPS

        trace.ended_at = time.time()
        trace.final_observation = obs
        if trace.status is not TraceStatus.COMPLETED:
            # A richer signal on failure, per section 3.5. Only here, not per step.
            self.recorder.screenshot(obs.screenshot, "failure")
        self.recorder.event(
            "discovery.result",
            status=trace.status.value,
            steps=len(trace.steps),
            outputs=trace.outputs,
        )
        return trace

    async def _decide(self, turns: list[Turn], trace: Trace) -> Completion | None:
        try:
            completion = await self.llm.complete(
                system=SYSTEM_PROMPT, turns=turns, tools=TOOLS
            )
        except Exception as exc:
            self.recorder.event("llm.error", error=f"{type(exc).__name__}: {exc}")
            return None
        trace.model = completion.model
        self.recorder.event(
            "llm.completion",
            model=completion.model,
            fallback=completion.served_by_fallback,
            text=completion.text[:400],
            calls=[c.name for c in completion.calls],
        )
        return completion

    async def _execute(
        self, index: int, call, obs: Observation, trace: Trace
    ) -> tuple[TraceStep, Observation]:
        action, output_name = self._to_action(call)
        # Resolve through the surface so the loop's bookkeeping sees the same
        # node the action will act on. Looking it up independently is how a step
        # succeeds on screen but gets recorded with no target - and an untargeted
        # step compiles into an unusable artifact.
        if action.node_id:
            action.node_id = self.surface.resolve_node_id(action.node_id) or action.node_id
        node = obs.by_id(action.node_id) if action.node_id else None

        step = TraceStep(
            index=index,
            action=action,
            outcome=StepOutcome.FAILED,
            before_url=obs.url,
            before_title=obs.title,
            model_reason=str(call.args.get("reason", ""))[:400],
        )
        if node is not None:
            step.target_role = node.role.value
            step.target_name = node.name
            step.target_path = node.path
            step.target_frame = node.frame
            # Recorded so the compiler can describe this control later without
            # re-running anything. `target_label` is what rescues a nameless
            # input; `target_value_before` is what tells the compiler whether a
            # value assertion would be discriminating or vacuous (D-011).
            step.target_label = find_label_for(obs, node)
            step.target_value_before = node.value
            same_role = [
                n for n in obs.nodes if n.role is node.role and n.frame == node.frame
            ]
            if node in same_role:
                step.target_ordinal = same_role.index(node)

        verdict = self.policy.check(
            action,
            current_url=obs.url,
            control_name=node.name if node else "",
            routes=obs.routes(node),
        )
        # No declared_risk here: during discovery there is no artifact yet, so the
        # archetype config is the authority. The resulting class is recorded on
        # the step and is what a human reviews at approval time.
        step.risk, step.decision, step.policy_reason = (
            verdict.risk,
            verdict.decision,
            verdict.reason,
        )

        if verdict.decision is Decision.BLOCK:
            step.outcome = StepOutcome.REFUSED
            step.error = verdict.reason
            self.recorder.event("policy.blocked", reason=verdict.reason, action=action.type.value)
            return step, obs

        if verdict.decision is Decision.ESCALATE:
            step.outcome = StepOutcome.ESCALATED
            step.error = verdict.reason
            self.recorder.event("policy.escalated", reason=verdict.reason)
            return step, obs

        result = await self.surface.act(action)
        if result.ok:
            step.outcome = StepOutcome.OK
            if output_name and result.extracted is not None:
                safe, redactions = scrub_value(node.name if node else "", result.extracted)
                step.extracted = safe
                trace.outputs[output_name] = safe
                self.recorder.event(
                    "extract", output=output_name, redacted=bool(redactions)
                )
        else:
            step.error = result.error

        after = await self.surface.observe()
        step.after_url = after.url
        step.after_title = after.title
        before_texts = {n.name.strip() for n in obs.text_nodes() if n.name.strip()}
        step.new_texts = [
            t
            for t in (n.name.strip() for n in after.text_nodes())
            if t and t not in before_texts and len(t) <= 80
        ][:12]

        self.recorder.event(
            "step",
            index=index,
            action=action.type.value,
            target=f"{step.target_role}:{step.target_name or step.target_label}"[:120],
            outcome=step.outcome.value,
            risk=step.risk.value,
            why=step.model_reason,
            error=step.error,
            navigated=step.after_url != step.before_url,
        )
        return step, after

    @staticmethod
    def _to_action(call) -> tuple[Action, str | None]:
        args = call.args or {}
        reason = str(args.get("reason", ""))
        match call.name:
            case "observe":
                return Action(type=ActionType.WAIT_FOR, value="0.2", reason=reason), None
            case "click":
                return Action(
                    type=ActionType.CLICK, node_id=args.get("node_id"), reason=reason
                ), None
            case "type_text":
                return Action(
                    type=ActionType.TYPE,
                    node_id=args.get("node_id"),
                    value=str(args.get("text", "")),
                    reason=reason,
                ), None
            case "select_option":
                return Action(
                    type=ActionType.SELECT,
                    node_id=args.get("node_id"),
                    value=str(args.get("option", "")),
                    reason=reason,
                ), None
            case "read_value":
                return Action(
                    type=ActionType.READ, node_id=args.get("node_id"), reason=reason
                ), str(args.get("output_name") or "value")
        return Action(type=ActionType.WAIT_FOR, value="0.1", reason=reason), None


# Text that is a *value*, not a label. A locator anchored on one of these is
# circular: it can only ever find the record it was recorded against.
_VALUE_SHAPED = re.compile(
    r"""^\s*(?:
          [$€£]\s?[\d,]+\.?\d*      # currency
        | \d[\d,./-]*                # numbers, dates, ids
        | [*\d]{3}-[*\d]{2}-\d{4}   # ssn, masked or not
        | \d{4}-\d{5}-[A-Z]\d{2}    # account number
      )\s*$""",
    re.VERBOSE,
)


def looks_like_label(text: str) -> bool:
    """Is this text plausibly a field label rather than a field value?

    Labels contain letters, are short, and are not money, dates, or identifiers.
    The check matters more than it looks: anchoring an extraction on a value
    produces a locator that works for exactly one record - the one used during
    recording - and fails silently for every other. That failure mode is worse
    than not extracting at all, because it looks like success in testing.
    """
    stripped = text.strip().rstrip(":")
    if not stripped or len(stripped) > 40:
        return False
    if _VALUE_SHAPED.match(stripped):
        return False
    return any(ch.isalpha() for ch in stripped)


def find_label_for(obs: Observation, node: AXNode) -> str:
    """Best-effort human label for a control or a value.

    For an interactive control with an accessible name, that name is the label.
    Otherwise - a nameless input, or a value cell about to be read - walk
    backwards to the nearest text that *looks like a label*. In a table layout
    that is the cell to its left, which is how the mock app and its real-world
    ancestors are built.

    The shape filter is the load-bearing part: text that is a *value* (money,
    dates, identifiers) cannot be a label. Without it, reading a balance yields
    the balance as its own label, and the resulting locator only ever finds the
    record it was recorded against.

    **Known limit - nearest, not most distinctive.** A nearer but ambiguous label
    wins over a farther unique one. On the member screen the accounts grid
    labels a balance "Savings" (the account type) while the summary row labels
    one "Savings Balance"; both are correct for the node they sit beside, but
    "Savings" is the weaker anchor if the grid ever holds two savings accounts.
    A uniqueness-preferring variant was tried and reverted: the accessibility
    tree emits a cell and its inner StaticText as separate nodes, so occurrence
    counting is unreliable, and the heuristic could pass over the *correct*
    nearest label in favour of a unique but unrelated one. Ranked locators and
    the drift signal already cover the failure this would have prevented, so the
    simpler rule stays.
    """
    if node.interactive and node.name.strip():
        return node.name.strip()
    try:
        position = obs.nodes.index(node)
    except ValueError:
        return ""
    for candidate in reversed(obs.nodes[max(0, position - 12) : position]):
        if candidate.role in (Role.TEXT, Role.CELL) and looks_like_label(candidate.name):
            return candidate.name.strip()
    return ""
