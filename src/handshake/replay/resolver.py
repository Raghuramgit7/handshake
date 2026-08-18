"""Locator resolution.

Given a ``Target`` (several ranked descriptions of a control) and a live
``Observation``, find the node the artifact meant.

Two properties matter more than the individual strategies:

**Fallback.** Strategies are tried in confidence order and the first that
resolves unambiguously wins. This is what lets a capability survive an app that
regenerates control ids on every render and leaves half its inputs with no
accessible name - no single description would work for both a named button and
an anonymous textbox.

**Agreement as a drift signal.** After resolving, the remaining strategies are
evaluated too, and their verdicts recorded. When they agree, confidence is high
and nothing is reported. When a high-confidence strategy fails but a lower one
succeeds, or two strategies point at different nodes, the run still proceeds - 
but it says so. That is a free early warning that the screen has changed, and it
costs one extra pass over an in-memory list.

Brief section 3.3 calls UI drift *secondary* to runtime errors, so this is deliberately
a signal rather than a self-healing mechanism. Repairing a locator automatically
would mean the artifact no longer describes what replay actually does, which
trades a loud problem for a quiet one.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from handshake.artifact.schema import LocatorStrategy, StrategyKind, Target
from handshake.surface.types import AXNode, Observation, Role


@dataclass(slots=True)
class Resolution:
    node: AXNode | None
    strategy: LocatorStrategy | None = None
    #: One line per strategy: what it found, or why it did not.
    verdicts: list[str] = field(default_factory=list)
    #: Populated when strategies disagreed about which node is meant.
    drift: str = ""

    @property
    def found(self) -> bool:
        return self.node is not None

    @property
    def resolved_by(self) -> str:
        return self.strategy.kind.value if self.strategy else "none"

    def agreement(self) -> str:
        agreed = sum(1 for v in self.verdicts if v.startswith("ok"))
        return f"{agreed}/{len(self.verdicts)}"


def _norm(text: str | None) -> str:
    return (text or "").strip().casefold()


def _same_frame(node: AXNode, strategy: LocatorStrategy) -> bool:
    return not strategy.frame or node.frame == strategy.frame


def _prefer_frame(nodes: list[AXNode], strategy: LocatorStrategy) -> list[AXNode]:
    """Frame is a *preference*, not an identity.

    A control recorded in one frame should be looked for there first, but a
    frame mismatch must not be fatal. Two concrete reasons, both encountered:

   - The same screen appears in different frames depending on how it was
      reached. Sign-on is a top-level page normally, but renders *inside* the
      app shell when a session expires mid-flow. A strict frame filter means
      recovery cannot find the very controls it recorded.
   - Tenants running the same vendor product name their frames differently,
      so strictness would break cross-tenant reuse for no safety benefit.

    So: matches in the recorded frame win; otherwise matches anywhere are
    accepted, and the caller reports the fallback as drift.
    """
    if not strategy.frame:
        return nodes
    in_frame = [n for n in nodes if n.frame == strategy.frame]
    return in_frame or nodes


def _by_role_name(obs: Observation, s: LocatorStrategy) -> list[AXNode]:
    return _prefer_frame(
        [
            n
            for n in obs.nodes
            if _norm(n.name) == _norm(s.name) and (not s.role or n.role.value == s.role)
        ],
        s,
    )


def _by_label_proximity(obs: Observation, s: LocatorStrategy) -> list[AXNode]:
    """Find the control sitting next to a given piece of visible text.

    This is the strategy that rescues an anonymous input, and it works the way a
    person does: locate the label, then take the next control after it. In a
    table-layout form the label is the cell to the left, so "next control in
    reading order" is exactly right.

    Bounded to a short window after the label. Without the bound, a label with no
    control beside it silently adopts some unrelated control much further down
    the page - which resolves successfully and does the wrong thing.
    """
    label = _norm(s.label)
    if not label:
        return []

    matches: list[AXNode] = []
    for index, node in enumerate(obs.nodes):
        if node.role not in (Role.TEXT, Role.CELL, Role.HEADING):
            continue
        text = _norm(node.name)
        if text != label and not (len(label) > 6 and label in text):
            continue

        for candidate in obs.nodes[index + 1 : index + 9]:
            if candidate.frame != node.frame:
                continue  # a label cannot describe a control in another document
            if s.role and candidate.role.value != s.role:
                continue
            # A value being *read* is a text/cell node; a control being *acted
            # on* is interactive. Both are legitimate targets.
            if s.role or candidate.interactive or candidate.role in (Role.TEXT, Role.CELL):
                matches.append(candidate)
                break
    return _prefer_frame(matches, s)


def _by_text_equals(obs: Observation, s: LocatorStrategy) -> list[AXNode]:
    return _prefer_frame([n for n in obs.nodes if _norm(n.name) == _norm(s.text)], s)


def _by_ordinal(obs: Observation, s: LocatorStrategy) -> list[AXNode]:
    same = [n for n in obs.nodes if n.role.value == s.role and _same_frame(n, s)]
    if s.index is None or not (0 <= s.index < len(same)):
        return []
    return [same[s.index]]


def _by_path(obs: Observation, s: LocatorStrategy) -> list[AXNode]:
    return _prefer_frame([n for n in obs.nodes if n.path == s.path], s)


_STRATEGIES = {
    StrategyKind.ROLE_NAME: _by_role_name,
    StrategyKind.LABEL_PROXIMITY: _by_label_proximity,
    StrategyKind.TEXT_EQUALS: _by_text_equals,
    StrategyKind.ORDINAL_IN_ROLE: _by_ordinal,
    StrategyKind.STRUCTURAL_PATH: _by_path,
}


def resolve(target: Target, obs: Observation) -> Resolution:
    """Resolve a target against a live screen.

    Every strategy is evaluated, not just up to the first hit. Evaluating the
    rest is what produces the drift signal, and it is free - the observation is
    already in memory.
    """
    resolution = Resolution(node=None)
    hits: list[tuple[LocatorStrategy, AXNode]] = []

    for strategy in target.strategies:  # already sorted by confidence
        finder = _STRATEGIES.get(strategy.kind)
        if finder is None:  # pragma: no cover - schema keeps these in step
            resolution.verdicts.append(f"skip {strategy.kind.value}: unsupported")
            continue

        found = finder(obs, strategy)
        if len(found) == 1:
            hits.append((strategy, found[0]))
            resolution.verdicts.append(f"ok {strategy.kind.value}")
        elif not found:
            resolution.verdicts.append(f"miss {strategy.kind.value}: no match")
        else:
            # Ambiguity is not a resolution. Picking the first match would be a
            # coin flip on a bank screen.
            resolution.verdicts.append(
                f"miss {strategy.kind.value}: {len(found)} matches (ambiguous)"
            )

    if not hits:
        return resolution

    resolution.strategy, resolution.node = hits[0]

    distinct = {node.node_id for _, node in hits}
    if len(distinct) > 1:
        disagreeing = ", ".join(
            f"{s.kind.value}->{n.node_id}" for s, n in hits if n.node_id != resolution.node.node_id
        )
        resolution.drift = (
            f"strategies disagree: {resolution.strategy.kind.value}"
            f"->{resolution.node.node_id} vs {disagreeing}"
        )
    elif resolution.strategy.kind is not target.strategies[0].kind:
        resolution.drift = (
            f"primary strategy {target.strategies[0].kind.value} did not resolve; "
            f"fell back to {resolution.strategy.kind.value}"
        )

    return resolution
