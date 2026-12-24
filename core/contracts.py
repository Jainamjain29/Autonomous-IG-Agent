"""Core contracts and data structures for agents and workflow runs."""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from typing import Any, Dict, List, Optional


class AgentError(Exception):
    """Base exception for agent errors."""
    pass


@dataclass
class CharacterImage:
    """Single labeled reference image belonging to a character."""
    label: str
    path: str
    mime_type: str = "image/png"
    sort_order: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> CharacterImage:
        return cls(
            label=str(data.get("label") or "").strip(),
            path=str(data.get("path") or "").strip(),
            mime_type=str(data.get("mime_type") or "image/png").strip() or "image/png",
            sort_order=int(data.get("sort_order", 0) or 0),
        )


@dataclass
class CharacterModel:
    """Reusable character definition with one or more labeled reference images."""
    id: str
    name: str
    description: str = ""
    images: List[CharacterImage] = field(default_factory=list)

    def get_image(self, label: Optional[str] = None) -> Optional[CharacterImage]:
        """Return image matching label (case-insensitive), falling back to the first image."""
        if not self.images:
            return None
        if label is not None and str(label).strip():
            target = str(label).strip().lower()
            for img in self.images:
                if img.label.strip().lower() == target:
                    return img
        return self.images[0]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "images": [img.to_dict() for img in self.images],
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> CharacterModel:
        raw_images = data.get("images") or []
        images: List[CharacterImage] = []
        for item in raw_images:
            if isinstance(item, CharacterImage):
                images.append(item)
            elif isinstance(item, dict):
                images.append(CharacterImage.from_dict(item))
        images.sort(key=lambda img: img.sort_order)
        return cls(
            id=str(data.get("id") or "").strip(),
            name=str(data.get("name") or "").strip(),
            description=str(data.get("description") or "").strip(),
            images=images,
        )


@dataclass
class RunSpec:
    """Specification defining the parameters of a video creation/publishing run."""
    mode: str = "generate"  # generate | script | character | video
    topic: Optional[str] = None
    script: Optional[str] = None
    character_text: Optional[str] = None
    character_image: Optional[str] = None
    characters: List[CharacterModel] = field(default_factory=list)
    video_path: Optional[str] = None
    platforms: List[str] = field(default_factory=lambda: ["instagram"])
    video: Optional[Dict[str, Any]] = None
    video_engine: Optional[str] = None
    user_id: str = "local"
    extra: Dict[str, Any] = field(default_factory=dict)

    def resolved_characters(self) -> List[CharacterModel]:
        """Return configured multi-characters, or a synthetic single character from legacy fields."""
        if self.characters:
            return list(self.characters)
        desc = (self.character_text or "").strip()
        img_path = (self.character_image or "").strip()
        if desc or img_path:
            images = [CharacterImage(label="Front", path=img_path)] if img_path else []
            return [
                CharacterModel(
                    id="char_1",
                    name="Character",
                    description=desc,
                    images=images,
                )
            ]
        return []

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data["user_id"] = (data.get("user_id") or "").strip() or "local"
        data["characters"] = [
            c.to_dict() if hasattr(c, "to_dict") else c for c in self.characters
        ]
        return data

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> RunSpec:
        valid_fields = {
            "mode", "topic", "script", "character_text",
            "character_image", "characters", "video_path", "platforms", "video",
            "video_engine", "user_id", "extra"
        }
        filtered = {k: v for k, v in data.items() if k in valid_fields}
        raw_chars = filtered.get("characters")
        parsed_chars: List[CharacterModel] = []
        if isinstance(raw_chars, list):
            for item in raw_chars:
                if isinstance(item, CharacterModel):
                    parsed_chars.append(item)
                elif isinstance(item, dict):
                    parsed_chars.append(CharacterModel.from_dict(item))
        filtered["characters"] = parsed_chars
        filtered["user_id"] = (filtered.get("user_id") or "").strip() or "local"
        return cls(**filtered)


@dataclass
class AgentTask:
    """Task assigned to an agent during a pipeline run."""
    run_id: str
    run_dir: str
    spec: RunSpec
    inputs: Dict[str, Any] = field(default_factory=dict)
    user_id: str = "local"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "run_id": self.run_id,
            "run_dir": self.run_dir,
            "spec": self.spec.to_dict(),
            "inputs": self.inputs,
            "user_id": (self.user_id or "").strip() or "local",
        }


@dataclass
class AgentResult:
    """Result returned by an agent after execution."""
    status: str  # ok | failed | skipped | waiting_for_quota
    outputs: Dict[str, str] = field(default_factory=dict)  # map of key to output file path
    summary: str = ""
    error: Optional[str] = None
    meta: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> AgentResult:
        return cls(
            status=data.get("status", "failed"),
            outputs=data.get("outputs", {}),
            summary=data.get("summary", ""),
            error=data.get("error"),
            meta=dict(data.get("meta") or {}),
        )
