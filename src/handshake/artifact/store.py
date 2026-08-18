"""Artifact storage: plain JSON files on disk.

No database. "Reviewable" (section 3.2) means a human can read and diff it, and a git
diff of a capability is the most honest review surface available - you can see
exactly which step changed between two recordings of the same flow.
"""

from __future__ import annotations

import json
from pathlib import Path

from handshake.artifact.schema import CapabilityArtifact

CAPABILITY_ROOT = Path("capabilities")


def artifact_path(artifact: CapabilityArtifact, root: Path = CAPABILITY_ROOT) -> Path:
    return root / artifact.contract.app.archetype / f"{artifact.contract.id}.json"


def save_artifact(artifact: CapabilityArtifact, root: Path = CAPABILITY_ROOT) -> Path:
    path = artifact_path(artifact, root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(artifact.model_dump(mode="json", by_alias=True, exclude_none=True), indent=2),
        encoding="utf-8",
    )
    return path


def load_artifact(path: str | Path) -> CapabilityArtifact:
    """Validate on load, never duck-type.

    A malformed or stale-schema artifact must fail here, loudly, rather than
    halfway through a replay against a live banking screen.
    """
    return CapabilityArtifact.model_validate_json(Path(path).read_text(encoding="utf-8"))
