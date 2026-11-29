"""Local disk ArtifactStore keeping heavy payloads out of LLM context."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from .schemas import ArtifactRef, short_id, utc_now


class ArtifactStore:
    """Stores full tool outputs/reports on disk and hands back compact handles."""

    def __init__(self, root: str | Path, *, owner: str = "default"):
        self.root = Path(root).resolve()
        self.owner = owner
        self.root.mkdir(parents=True, exist_ok=True)
        self._index: dict[str, ArtifactRef] = {}
        self._load_index()

    @property
    def _index_path(self) -> Path:
        return self.root / "index.json"

    def _load_index(self) -> None:
        if not self._index_path.exists():
            return
        try:
            raw = json.loads(self._index_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        for item in raw.get("artifacts", []):
            if item.get("owner") == self.owner:
                ref = ArtifactRef.model_validate(item["ref"])
                self._index[ref.artifact_id] = ref

    def _save_index(self) -> None:
        payload = {
            "updated_at": utc_now(),
            "artifacts": [
                {"owner": self.owner, "ref": ref.model_dump(mode="json")}
                for ref in self._index.values()
            ],
        }
        self._index_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    def save(self, kind: str, payload: Any, *, summary: str, artifact_id: str | None = None) -> ArtifactRef:
        aid = artifact_id or short_id(kind)
        if isinstance(payload, str):
            encoded = payload.encode("utf-8")
            ext = ".txt"
        else:
            encoded = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
            ext = ".json"
        digest = hashlib.sha256(encoded).hexdigest()
        target = (self.root / f"{aid}{ext}").resolve()
        if self.root not in target.parents:
            raise ValueError("Artifact path escaped store boundary")
        target.write_bytes(encoded)
        ref = ArtifactRef(
            artifact_id=aid,
            kind=kind,
            summary=summary[:240],
            content_hash=digest,
            uri=str(target),
            bytes_size=len(encoded),
        )
        self._index[aid] = ref
        self._save_index()
        return ref

    def get_ref(self, artifact_id: str) -> ArtifactRef | None:
        return self._index.get(artifact_id)

    def read(self, artifact_id: str) -> Any:
        ref = self._index.get(artifact_id)
        if ref is None:
            raise KeyError(f"Unknown artifact: {artifact_id}")
        path = Path(ref.uri).resolve()
        if self.root not in path.parents or not path.exists():
            raise FileNotFoundError(f"Artifact file missing or outside boundary: {artifact_id}")
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != ref.content_hash:
            raise ValueError(f"Artifact integrity check failed: {artifact_id}")
        text = raw.decode("utf-8")
        return json.loads(text) if path.suffix == ".json" else text

    def list_refs(self, kind: str | None = None) -> list[ArtifactRef]:
        refs = list(self._index.values())
        return [ref for ref in refs if kind is None or ref.kind == kind]
