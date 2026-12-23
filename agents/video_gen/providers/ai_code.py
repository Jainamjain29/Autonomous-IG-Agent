"""AI Code animation engine: AI-coded HTML/CSS/SVG animations rendered via Playwright."""
from __future__ import annotations

import base64
import json
import re
import subprocess
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import imageio_ffmpeg
from playwright.sync_api import sync_playwright

from core.llm import complete
from agents.video_gen.defaults import (
    DEFAULT_CLIP_DURATION_S,
    DEFAULT_FPS,
    DEFAULT_HEIGHT,
    DEFAULT_WIDTH,
    MAX_CLIP_DURATION_S,
    MIN_CLIP_DURATION_S,
    RENDER_TIMEOUT_S,
)
from agents.video_gen.probe import probe_video
from agents.video_gen.providers.base import (
    Capabilities,
    CharacterModel,
    ClipInfo,
    VideoProvider,
    register_provider,
)


DEFAULT_BACKGROUND_STYLE = "Clean dark gradient backdrop with subtle depth and minimal geometric texture"
DEFAULT_LINE_WEIGHT = "3px crisp vector strokes with rounded caps and joins"
DEFAULT_LIGHTING = "Soft top-left key light with subtle rim highlights and grounded shadows"

DESIGN_KIT_SCHEMA = {
    "type": "object",
    "properties": {
        "palette": {
            "type": "object",
            "properties": {
                "primary": {"type": "string"},
                "secondary": {"type": "string"},
                "accent": {"type": "string"},
                "background": {"type": "string"},
                "text": {"type": "string"},
            },
            "required": ["primary", "background", "text"],
        },
        "fonts": {
            "type": "object",
            "properties": {
                "heading": {"type": "string"},
                "body": {"type": "string"},
            },
            "required": ["heading", "body"],
        },
        "background_style": {"type": "string"},
        "line_weight": {"type": "string"},
        "lighting": {"type": "string"},
        "character_svg": {"type": "string"},
    },
    "required": ["palette", "fonts", "character_svg"],
}

DESIGN_KIT_NO_SVG_SCHEMA = {
    "type": "object",
    "properties": {
        "palette": {
            "type": "object",
            "properties": {
                "primary": {"type": "string"},
                "secondary": {"type": "string"},
                "accent": {"type": "string"},
                "background": {"type": "string"},
                "text": {"type": "string"},
            },
            "required": ["primary", "background", "text"],
        },
        "fonts": {
            "type": "object",
            "properties": {
                "heading": {"type": "string"},
                "body": {"type": "string"},
            },
            "required": ["heading", "body"],
        },
        "background_style": {"type": "string"},
        "line_weight": {"type": "string"},
        "lighting": {"type": "string"},
    },
    "required": ["palette", "fonts"],
}

SCENE_HTML_SCHEMA = {
    "type": "object",
    "properties": {
        "html": {"type": "string"},
    },
    "required": ["html"],
}


_MODEL_SHEET_KEYWORD_RE = re.compile(
    r"(?:model[\s_-]+sheet|swatch|expression|color[\s_-]+palette|spec-|turnaround|grid|panel)",
    re.IGNORECASE,
)
_TOP_GROUP_FIGURE_RE = re.compile(
    r"(?:^|[-_\s])(figure|pose|character|expression|panel|view|front|side|back|head)s?(?:$|[-_\s]|\d)",
    re.IGNORECASE,
)
_MULTI_VIEW_ID_RE = re.compile(
    r"(?:^|[-_\s])(view|pose|panel|front|side|back|expr|expression|turnaround|sheet|fig|figure|char|character|frame|cell|tile|variant)s?(?:$|[-_\s]|\d)",
    re.IGNORECASE,
)
_CHILD_MULTI_POSE_RE = re.compile(
    r"(?:^|[-_\s])(figure|pose|character|expression|panel|view|front|side|back|turnaround|sheet)s?(?:$|[-_\s]|\d)",
    re.IGNORECASE,
)
_HEAD_GROUP_RE = re.compile(
    r"(?:^|[-_\s])heads?(?:$|[-_\s]|\d)",
    re.IGNORECASE,
)
_SHAPE_TAGS = {"path", "circle", "ellipse", "rect", "polygon", "polyline", "line"}
_PATH_TOKEN_RE = re.compile(r"[A-Za-z]|[-+]?(?:\d*\.\d+|\d+)(?:[eE][-+]?\d+)?")


def has_requested_character(character: Any) -> bool:
    """Return True only if character specifies a non-empty description or reference image."""
    if character is None:
        return False
    if isinstance(character, dict):
        desc = character.get("description")
        ref = character.get("reference_image") or character.get("image_path")
    else:
        desc = getattr(character, "description", None)
        ref = getattr(character, "reference_image", None) or getattr(character, "image_path", None)
    has_desc = isinstance(desc, str) and bool(desc.strip())
    has_ref = isinstance(ref, str) and bool(ref.strip())
    return has_desc or has_ref


def _normalize_design_kit(kit_data: Dict[str, Any]) -> Dict[str, Any]:
    """Ensure visual cohesion fields exist with sensible defaults."""
    normalized = dict(kit_data)
    if not isinstance(normalized.get("background_style"), str) or not normalized["background_style"].strip():
        normalized["background_style"] = DEFAULT_BACKGROUND_STYLE
    if not isinstance(normalized.get("line_weight"), str) or not normalized["line_weight"].strip():
        normalized["line_weight"] = DEFAULT_LINE_WEIGHT
    if not isinstance(normalized.get("lighting"), str) or not normalized["lighting"].strip():
        normalized["lighting"] = DEFAULT_LIGHTING
    return normalized


def _local_name(tag: Any) -> str:
    if not isinstance(tag, str):
        return ""
    if "}" in tag:
        return tag.rsplit("}", 1)[-1].lower()
    return tag.lower()


def _parse_svg_length(value: Optional[str], reference: float) -> Optional[float]:
    if value is None:
        return None
    raw = value.strip().lower()
    if not raw:
        return None
    if raw.endswith("%"):
        try:
            pct = float(raw[:-1].strip())
        except ValueError:
            return None
        return (pct / 100.0) * reference if reference > 0 else None
    raw = re.sub(r"(?:px|pt|em|rem|cm|mm|in)$", "", raw).strip()
    try:
        return float(raw)
    except ValueError:
        return None


def _extract_viewbox_dims(root: ET.Element) -> Tuple[float, float]:
    vb = None
    for attr_name, attr_val in root.attrib.items():
        if _local_name(attr_name) == "viewbox":
            vb = attr_val
            break
    if vb:
        parts = re.split(r"[\s,]+", vb.strip())
        if len(parts) == 4:
            try:
                w = float(parts[2])
                h = float(parts[3])
                if w > 0 and h > 0:
                    return w, h
            except ValueError:
                pass
    w_val = _parse_svg_length(root.attrib.get("width"), 0.0)
    h_val = _parse_svg_length(root.attrib.get("height"), 0.0)
    if w_val and h_val and w_val > 0 and h_val > 0:
        return w_val, h_val
    return 0.0, 0.0


def _group_label(elem: ET.Element) -> str:
    parts: List[str] = []
    for k, v in elem.attrib.items():
        lk = _local_name(k)
        if lk in ("id", "class", "label", "aria-label", "data-name", "data-label") or lk.startswith("data-"):
            if v:
                parts.append(str(v))
    return " ".join(parts)


def _count_shape_descendants(elem: ET.Element) -> int:
    count = 0
    for child in elem.iter():
        if _local_name(child.tag) in _SHAPE_TAGS:
            count += 1
    return count


def _path_bbox(d: str) -> Optional[Tuple[float, float, float, float]]:
    """Compute approximate bounding box (min_x, min_y, max_x, max_y) of an SVG path."""
    tokens = _PATH_TOKEN_RE.findall(d or "")
    if not tokens:
        return None

    xs: List[float] = []
    ys: List[float] = []
    idx = 0
    cmd = ""
    cx, cy = 0.0, 0.0
    sx, sy = 0.0, 0.0

    def _is_cmd(tok: str) -> bool:
        return len(tok) == 1 and tok.isalpha()

    def _read_num() -> float:
        nonlocal idx
        val = float(tokens[idx])
        idx += 1
        return val

    def _record(x: float, y: float) -> None:
        xs.append(x)
        ys.append(y)

    n = len(tokens)
    while idx < n:
        if _is_cmd(tokens[idx]):
            cmd = tokens[idx]
            idx += 1
        if not cmd:
            break

        try:
            upper = cmd.upper()
            rel = cmd.islower()
            if upper == "Z":
                cx, cy = sx, sy
                cmd = ""
            elif upper == "M":
                x = _read_num()
                y = _read_num()
                cx, cy = (cx + x, cy + y) if rel else (x, y)
                sx, sy = cx, cy
                _record(cx, cy)
                cmd = "l" if rel else "L"
            elif upper == "L":
                x = _read_num()
                y = _read_num()
                cx, cy = (cx + x, cy + y) if rel else (x, y)
                _record(cx, cy)
            elif upper == "H":
                x = _read_num()
                cx = (cx + x) if rel else x
                _record(cx, cy)
            elif upper == "V":
                y = _read_num()
                cy = (cy + y) if rel else y
                _record(cx, cy)
            elif upper == "C":
                x1, y1 = _read_num(), _read_num()
                x2, y2 = _read_num(), _read_num()
                x, y = _read_num(), _read_num()
                if rel:
                    x1, y1 = cx + x1, cy + y1
                    x2, y2 = cx + x2, cy + y2
                    x, y = cx + x, cy + y
                _record(x1, y1)
                _record(x2, y2)
                _record(x, y)
                cx, cy = x, y
            elif upper in ("S", "Q"):
                x1, y1 = _read_num(), _read_num()
                x, y = _read_num(), _read_num()
                if rel:
                    x1, y1 = cx + x1, cy + y1
                    x, y = cx + x, cy + y
                _record(x1, y1)
                _record(x, y)
                cx, cy = x, y
            elif upper == "T":
                x, y = _read_num(), _read_num()
                cx, cy = (cx + x, cy + y) if rel else (x, y)
                _record(cx, cy)
            elif upper == "A":
                _read_num()  # rx
                _read_num()  # ry
                _read_num()  # x-axis-rotation
                _read_num()  # large-arc-flag
                _read_num()  # sweep-flag
                x, y = _read_num(), _read_num()
                cx, cy = (cx + x, cy + y) if rel else (x, y)
                _record(cx, cy)
            else:
                break
        except (ValueError, IndexError):
            break

    if not xs or not ys:
        return None
    return min(xs), min(ys), max(xs), max(ys)


def validate_character_svg(svg_text: str) -> List[str]:
    """Validate an AI-generated character SVG and return a list of error strings (empty = valid)."""
    errors: List[str] = []
    if not isinstance(svg_text, str) or not svg_text.strip():
        return ["character_svg is empty"]

    # Check raw XML comments for model-sheet/poster keywords before ElementTree strips them
    for comment in re.findall(r"<!--(.*?)-->", svg_text, re.DOTALL):
        match = _MODEL_SHEET_KEYWORD_RE.search(comment)
        if match:
            errors.append(f"SVG comment contains disallowed poster/model-sheet keyword: '{match.group(0)}'")

    try:
        root = ET.fromstring(svg_text.strip())
    except ET.ParseError as exc:
        return [f"character_svg failed XML parsing: {exc}"]

    if _local_name(root.tag) != "svg":
        return [f"Root element must be <svg>, got <{_local_name(root.tag) or root.tag}>"]

    vb_w, vb_h = _extract_viewbox_dims(root)

    found_text_elem = False
    found_keywords: List[str] = []
    for elem in root.iter():
        tag = _local_name(elem.tag)
        if tag in ("text", "tspan"):
            found_text_elem = True

        # Inspect attributes for model-sheet / poster keywords
        for attr_name, attr_val in elem.attrib.items():
            lattr = _local_name(attr_name)
            if lattr in ("id", "title", "desc", "class", "aria-label", "label") or lattr.startswith("data-"):
                match = _MODEL_SHEET_KEYWORD_RE.search(str(attr_val))
                if match:
                    found_keywords.append(f"{lattr}='{attr_val}' ({match.group(0)})")

        # Inspect title/desc text content
        if tag in ("title", "desc") and elem.text:
            match = _MODEL_SHEET_KEYWORD_RE.search(elem.text)
            if match:
                found_keywords.append(f"<{tag}> contains '{match.group(0)}'")

    if found_text_elem:
        errors.append("SVG must not contain <text> or <tspan> elements")

    if found_keywords:
        sample = ", ".join(dict.fromkeys(found_keywords))
        errors.append(f"SVG contains disallowed model-sheet/poster keywords: {sample}")

    # Check for multiple figure/pose/panel/expression groups
    top_groups = [child for child in list(root) if _local_name(child.tag) == "g"]
    top_figure_groups = [g for g in top_groups if _TOP_GROUP_FIGURE_RE.search(_group_label(g))]
    if len(top_figure_groups) > 1:
        labels = [_group_label(g) or "<g>" for g in top_figure_groups]
        errors.append(f"SVG contains multiple top-level figure/pose/view groups ({len(top_figure_groups)}): {', '.join(labels)}")
    else:
        multi_shape_view_groups = [
            g for g in top_groups
            if _MULTI_VIEW_ID_RE.search(_group_label(g)) and _count_shape_descendants(g) >= 2
        ]
        if len(multi_shape_view_groups) > 1:
            labels = [_group_label(g) or "<g>" for g in multi_shape_view_groups]
            errors.append(f"SVG contains multiple multi-shape view/panel groups ({len(multi_shape_view_groups)}): {', '.join(labels)}")

    if len(top_groups) == 1:
        child_groups = [c for c in list(top_groups[0]) if _local_name(c.tag) == "g"]
        child_pose_groups = [g for g in child_groups if _CHILD_MULTI_POSE_RE.search(_group_label(g))]
        if len(child_pose_groups) > 1:
            labels = [_group_label(g) or "<g>" for g in child_pose_groups]
            errors.append(f"SVG contains multiple pose/panel/expression groups inside root group ({len(child_pose_groups)}): {', '.join(labels)}")
        child_head_groups = [g for g in child_groups if _HEAD_GROUP_RE.search(_group_label(g))]
        if len(child_head_groups) > 1:
            labels = [_group_label(g) or "<g>" for g in child_head_groups]
            errors.append(f"SVG contains multiple head groups inside root group ({len(child_head_groups)}): {', '.join(labels)}")

    # Check for full-viewBox background <rect> or <path>
    for elem in root.iter():
        tag = _local_name(elem.tag)
        if tag == "rect":
            raw_w = (elem.attrib.get("width") or "").strip()
            raw_h = (elem.attrib.get("height") or "").strip()
            is_pct_full = raw_w == "100%" and raw_h == "100%"
            w_val = _parse_svg_length(raw_w, vb_w)
            h_val = _parse_svg_length(raw_h, vb_h)
            covers_vb = (
                vb_w > 0
                and vb_h > 0
                and w_val is not None
                and h_val is not None
                and w_val >= 0.85 * vb_w
                and h_val >= 0.85 * vb_h
            )
            if is_pct_full or covers_vb:
                errors.append(
                    f"SVG contains background <rect> covering >=85% of viewBox (width='{raw_w}', height='{raw_h}')"
                )
        elif tag == "path" and vb_w > 0 and vb_h > 0:
            bbox = _path_bbox(elem.attrib.get("d", ""))
            if bbox is not None:
                min_x, min_y, max_x, max_y = bbox
                span_w = max_x - min_x
                span_h = max_y - min_y
                if span_w >= 0.85 * vb_w and span_h >= 0.85 * vb_h:
                    errors.append(
                        f"SVG contains <path> spanning >=85% of both viewBox dimensions "
                        f"({span_w:.1f}x{span_h:.1f} vs {vb_w:.1f}x{vb_h:.1f})"
                    )

    return errors


class AICodeProvider(VideoProvider):
    """Generates animations via AI-coded HTML/CSS/SVG and renders deterministically using Playwright.

    All LLM calls go through ``core.llm.complete(agent="video_gen", ...)`` without
    hard-coding a model name, so whatever model is configured in AI Settings for
    ``video_gen`` (Claude, Gemini, or any ``openai_compat`` endpoint) is used.
    """

    def __init__(self, render_timeout_s: float = RENDER_TIMEOUT_S):
        super().__init__(
            name="ai_code",
            capabilities=Capabilities(
                supports_9x16=True,
                supports_reference_image=True,
                native_clip_s=None,
                max_clip_s=MAX_CLIP_DURATION_S,
            ),
        )
        self.design_kit: Optional[Dict[str, Any]] = None
        self.character_svg: str = ""
        self.character_slot_content: str = ""
        self.character_viewbox: str = "0 0 500 500"
        self.agent_dir: Optional[Path] = None
        self.render_timeout_s: float = render_timeout_s
        self.last_scene_timings: Dict[Any, Dict[str, float]] = {}
        self._timings_lock = threading.Lock()

    def _extract_viewbox(self, svg_text: str) -> str:
        """Extract viewBox from SVG markup if available, otherwise return default."""
        match = re.search(r'viewBox=["\']([^"\']+)["\']', svg_text, re.IGNORECASE)
        if match:
            return match.group(1).strip()
        return "0 0 500 500"

    def prepare(self, run_ctx: Dict[str, Any], character: CharacterModel) -> None:
        """Prepare design kit and (only when requested) character slot content once per run."""
        run_dir = Path(run_ctx["run_dir"])
        self.agent_dir = Path(run_ctx.get("agent_dir") or (run_dir / "video_gen"))
        self.agent_dir.mkdir(parents=True, exist_ok=True)

        kit_file = self.agent_dir / "design_kit.json"
        svg_file = self.agent_dir / "character.svg"

        want_character = has_requested_character(character)
        if not want_character:
            # No character requested: do NOT generate, write, or reuse character.svg
            self.character_svg = ""
            self.character_slot_content = ""
            self.character_viewbox = ""

            if kit_file.exists():
                try:
                    with open(kit_file, "r", encoding="utf-8") as f:
                        cached_kit = json.load(f)
                    if isinstance(cached_kit, dict) and cached_kit:
                        self.design_kit = _normalize_design_kit(cached_kit)
                        return
                except Exception:
                    pass

            system_prompt = (
                "You are an expert creative director. "
                "Produce a cohesive design kit for a 9:16 vertical short-form video series. "
                "FONTS MUST BE SYSTEM/WEB-SAFE ONLY (e.g. 'Impact, Arial Black, sans-serif' or 'system-ui, -apple-system, sans-serif'). "
                "NEVER request external web fonts or CDN resources. "
                "Return JSON with ONLY 'palette', 'fonts', 'background_style', 'line_weight', and 'lighting'."
            )
            user_content = (
                "Generate the design kit JSON containing palette, fonts, background_style, line_weight, and lighting."
            )
            resp = complete(
                agent="video_gen",
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_content},
                ],
                json_schema=DESIGN_KIT_NO_SVG_SCHEMA,
            )
            kit_data = resp.data if isinstance(resp.data, dict) else json.loads(resp.text)
            kit_data = _normalize_design_kit(kit_data)
            self.design_kit = kit_data
            with open(kit_file, "w", encoding="utf-8") as f:
                json.dump(kit_data, f, indent=2, ensure_ascii=False)
            return

        # Check for reference image
        has_ref_image = bool(character.reference_image and Path(character.reference_image).is_file())

        if has_ref_image:
            # If reference image supplied: character = the image. Skip SVG generation!
            # Never send image bytes as text to the LLM.
            ref_path = Path(character.reference_image)
            ext = ref_path.suffix.lower().lstrip(".")
            mime = "image/jpeg" if ext in ("jpg", "jpeg") else f"image/{ext}"
            with open(ref_path, "rb") as f:
                b64_data = base64.b64encode(f.read()).decode("utf-8")
            data_uri = f"data:{mime};base64,{b64_data}"
            self.character_slot_content = f'<img src="{data_uri}" style="width:100%;height:100%;object-fit:contain;display:block;" alt="character" />'
            self.character_svg = self.character_slot_content
            self.character_viewbox = "aspect ratio of reference image (scalable 1:1 image container)"

            # Save character asset
            with open(svg_file, "w", encoding="utf-8") as f:
                f.write(self.character_slot_content)

            # Check if kit file exists
            if kit_file.exists():
                try:
                    with open(kit_file, "r", encoding="utf-8") as f:
                        cached_kit = json.load(f)
                    if isinstance(cached_kit, dict) and cached_kit:
                        self.design_kit = _normalize_design_kit(cached_kit)
                        return
                except Exception:
                    pass

            # Prompt LLM for visual design kit fields only (no image bytes sent)
            system_prompt = (
                "You are an expert creative director. "
                "Produce a cohesive design kit for a 9:16 vertical short-form video series. "
                "FONTS MUST BE SYSTEM/WEB-SAFE ONLY (e.g. 'Impact, Arial Black, sans-serif' or 'system-ui, -apple-system, sans-serif'). "
                "NEVER request external web fonts or CDN resources. "
                "Return JSON with 'palette', 'fonts', 'background_style', 'line_weight', and 'lighting'."
            )
            user_content = (
                f"{character.locked_block}\n\n"
                "Generate the design kit JSON containing palette, fonts, background_style, line_weight, and lighting. "
                "The character will be provided as an image asset."
            )
            resp = complete(
                agent="video_gen",
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_content},
                ],
                json_schema=DESIGN_KIT_NO_SVG_SCHEMA,
            )
            kit_data = resp.data if isinstance(resp.data, dict) else json.loads(resp.text)
            kit_data = _normalize_design_kit(kit_data)
            self.design_kit = kit_data
            with open(kit_file, "w", encoding="utf-8") as f:
                json.dump(kit_data, f, indent=2, ensure_ascii=False)
            return

        # Character requested with no reference image: check cached files
        if kit_file.exists() and svg_file.exists():
            try:
                with open(kit_file, "r", encoding="utf-8") as f:
                    cached_kit = json.load(f)
                with open(svg_file, "r", encoding="utf-8") as f:
                    self.character_svg = f.read()
                self.character_slot_content = self.character_svg
                self.character_viewbox = self._extract_viewbox(self.character_svg)
                if isinstance(cached_kit, dict) and cached_kit and self.character_svg:
                    self.design_kit = _normalize_design_kit(cached_kit)
                    return
            except Exception:
                pass

        # Call LLM once to create design kit and validated single-figure transparent inline SVG
        system_prompt = (
            "You are an expert creative director and SVG motion designer. "
            "Produce a cohesive design kit for a 9:16 vertical short-form video series. "
            "FONTS MUST BE SYSTEM/WEB-SAFE ONLY (e.g. 'Impact, Arial Black, sans-serif' or 'system-ui, -apple-system, sans-serif'). "
            "NEVER request external web fonts or CDN resources. "
            "For 'character_svg', generate ONE full-body figure on a transparent background, "
            "with NO text, labels, borders, panels, swatches, expression grids, or background shapes. "
            "Return JSON with 'palette', 'fonts', 'background_style', 'line_weight', 'lighting', and 'character_svg'."
        )
        user_content = (
            f"{character.locked_block}\n\n"
            "Generate the design kit JSON containing palette, fonts, background_style, line_weight, lighting, "
            "and inline character_svg.\n"
            "Strict character_svg requirements: ONE full-body figure on a transparent background, "
            "NO <text>/<tspan>, NO labels, NO borders, NO panels, NO swatches, NO expression grids, "
            "NO turnaround/model sheet, and NO background rectangle or full-viewBox shape."
        )
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ]

        resp = complete(
            agent="video_gen",
            messages=messages,
            json_schema=DESIGN_KIT_SCHEMA,
        )
        kit_data = resp.data if isinstance(resp.data, dict) else json.loads(resp.text)
        svg_candidate = kit_data.get("character_svg", "")
        validation_errors = validate_character_svg(svg_candidate)

        if validation_errors:
            err_bullets = "\n".join(f"- {err}" for err in validation_errors)
            retry_messages = list(messages)
            retry_messages.append({"role": "assistant", "content": json.dumps(kit_data)})
            retry_messages.append({
                "role": "user",
                "content": (
                    "The character_svg failed validation with these errors:\n"
                    f"{err_bullets}\n\n"
                    "Please regenerate the design kit JSON with a valid character_svg containing "
                    "ONE full-body figure on a transparent background, with NO text, labels, borders, "
                    "panels, swatches, expression grids, or background shapes."
                ),
            })
            resp2 = complete(
                agent="video_gen",
                messages=retry_messages,
                json_schema=DESIGN_KIT_SCHEMA,
            )
            kit_data = resp2.data if isinstance(resp2.data, dict) else json.loads(resp2.text)
            svg_candidate = kit_data.get("character_svg", "")
            validation_errors = validate_character_svg(svg_candidate)
            if validation_errors:
                raise RuntimeError(
                    f"Generated character.svg failed validation after retry: {'; '.join(validation_errors)}"
                )

        kit_data = _normalize_design_kit(kit_data)
        self.design_kit = kit_data
        self.character_svg = svg_candidate
        self.character_slot_content = self.character_svg
        self.character_viewbox = self._extract_viewbox(self.character_svg)

        with open(kit_file, "w", encoding="utf-8") as f:
            json.dump(kit_data, f, indent=2, ensure_ascii=False)
        with open(svg_file, "w", encoding="utf-8") as f:
            f.write(self.character_svg)

    def generate(
        self,
        scene: Dict[str, Any],
        character: CharacterModel,
        out_path: Path,
        target: Optional[Dict[str, Any]] = None,
    ) -> ClipInfo:
        """Generate AI-coded HTML animation and render frame-by-frame to MP4."""
        target = target or {}
        scene_id = scene.get("id", 1)
        safe_id = re.sub(r"[^a-zA-Z0-9_\-]", "_", str(scene_id))

        # Clamp duration to 2.0 - 15.0 s
        raw_dur = float(target.get("duration_s", scene.get("duration_hint_s", DEFAULT_CLIP_DURATION_S)))
        duration_s = max(MIN_CLIP_DURATION_S, min(MAX_CLIP_DURATION_S, raw_dur))

        fps = int(target.get("fps", DEFAULT_FPS))
        width = int(target.get("width", DEFAULT_WIDTH))
        height = int(target.get("height", DEFAULT_HEIGHT))

        scenes_dir = out_path.parent.parent / "scenes" if out_path.parent.name == "clips" else out_path.parent / "scenes"
        scenes_dir.mkdir(parents=True, exist_ok=True)
        html_file = scenes_dir / f"{safe_id}.html"

        # Generate HTML with retry feedback
        self._generate_html_with_retry(
            scene=scene,
            character=character,
            duration_s=duration_s,
            width=width,
            height=height,
            html_file=html_file,
            out_path=out_path,
            fps=fps,
        )

        # Probe the rendered MP4
        probed_dur, probed_w, probed_h = probe_video(out_path)

        return ClipInfo(
            scene_id=scene_id,
            path=str(out_path),
            duration_s=probed_dur,
            width=probed_w,
            height=probed_h,
            provider=self.name,
        )

    def _generate_html_with_retry(
        self,
        scene: Dict[str, Any],
        character: CharacterModel,
        duration_s: float,
        width: int,
        height: int,
        html_file: Path,
        out_path: Path,
        fps: int,
    ) -> str:
        """Invoke LLM for HTML animation code; replace/strip {{CHARACTER}}; test render; retry once on error."""
        scene_id = scene.get("id", 1)
        want_character = has_requested_character(character)
        slot_content = self.character_slot_content if want_character else ""

        kit = _normalize_design_kit(self.design_kit or {})
        palette_str = json.dumps(kit.get("palette", {}))
        fonts_str = json.dumps(kit.get("fonts", {}))
        background_style = kit["background_style"]
        line_weight = kit["line_weight"]
        lighting = kit["lighting"]

        art_direction_block = (
            "ART DIRECTION & LAYOUT RULES (1080x1920 vertical 9:16):\n"
            "- One clear focal subject that shows what the narration says, readable in 1 second on a phone.\n"
            "- Safe layout zones on 1080x1920:\n"
            "  * Main subject strictly between y=270 and y=1080.\n"
            "  * y=1080 to y=1250 reserved for subtitles (keep clear).\n"
            "  * Below y=1250: background only.\n"
            "  * Keep 65 px clear on the left (x >= 65) and 120 px clear on the right (x <= 960).\n"
            "- On-screen text only if essential: at most 4 words, at least 64 px font size, never repeating the narration.\n"
            "- Continuous motion for the whole clip, with an entrance in the first 0.5 s. No static holds.\n"
            "- Match the shared design kit background_style, line_weight, and lighting so all scenes look like one video.\n\n"
        )

        character_contract_block = ""
        if want_character:
            character_contract_block = (
                "CHARACTER CONSISTENCY SLOT CONTRACT:\n"
                "- Scene HTML must NOT draw its own character SVG or embedded image.\n"
                "- Instead, place the literal token {{CHARACTER}} inside a container wrapper element that you position, scale, rotate, and animate "
                "(e.g. `<div class=\"character\" style=\"position:absolute; width:400px; height:400px;\">{{CHARACTER}}</div>`).\n"
                "- Animate the wrapper container only (via CSS transforms or Web Animations API).\n"
                "- The token {{CHARACTER}} is allowed 0 or more times per scene (some scenes may not show the character).\n\n"
            )

        system_prompt = (
            "You are an expert creative technologist who codes standalone, deterministic HTML5/CSS/SVG animations. "
            "You write self-contained HTML documents at 1080x1920 (vertical 9:16) that animate smoothly.\n\n"
            f"{art_direction_block}"
            f"{character_contract_block}"
            "RENDER CONTRACT REQUIREMENTS:\n"
            "1. The page MUST define `window.renderFrame(t_seconds)` where t_seconds is current playback time in seconds.\n"
            "2. When renderFrame(t) is called, the visual state of the document MUST be updated to correspond to time t.\n"
            "3. Web Animations API (element.animate) or CSS transitions/transforms controlled via renderFrame or currentTime are fully supported.\n"
            "4. NO EXTERNAL FETCHES OR NETWORKING: no Google Fonts, no external CDN JS/CSS, no external images.\n"
            "5. Use the provided design kit palette and web-safe fonts.\n"
            "6. Dimensions: exact 1080x1920 viewport (width: 1080px; height: 1920px; overflow: hidden; margin: 0; padding: 0;).\n"
            "Return JSON format matching schema: { 'html': '<!DOCTYPE html>...' }"
        )

        user_lines = [
            f"Scene ID: {scene_id}",
            f"Visual Prompt: {scene.get('visual_prompt', '')}",
            f"Narration Context (no audio voiceover needed, visuals only): {scene.get('narration', '')}",
            f"Target Duration: {duration_s} seconds",
            f"Design Kit Palette: {palette_str}",
            f"Design Kit Fonts: {fonts_str}",
            f"Design Kit background_style: {background_style}",
            f"Design Kit line_weight: {line_weight}",
            f"Design Kit lighting: {lighting}",
        ]
        if want_character:
            char_desc = character.description or "Main recurring character"
            viewbox_str = self.character_viewbox or "0 0 500 500 (1:1 square aspect ratio)"
            user_lines.append(f"Character Description: {char_desc}")
            user_lines.append(f"Character Container Aspect Ratio / ViewBox: {viewbox_str}")
            user_lines.append("")
            user_lines.append(
                "Write the complete self-contained HTML document. Remember: DO NOT draw the character. "
                "Place the literal token {{CHARACTER}} inside your animated wrapper container."
            )
        else:
            user_lines.append("")
            user_lines.append("Write the complete self-contained HTML document following all layout and motion rules.")

        user_content = "\n".join(user_lines)

        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ]

        llm_time_s = 0.0
        render_time_s = 0.0
        try:
            # Attempt 1
            t0 = time.perf_counter()
            resp = complete(
                agent="video_gen",
                messages=messages,
                json_schema=SCENE_HTML_SCHEMA,
            )
            llm_time_s += time.perf_counter() - t0
            html_data = resp.data if isinstance(resp.data, dict) else json.loads(resp.text)
            raw_html = html_data.get("html", "")

            # Replace {{CHARACTER}} with exact slot content (or strip when no character requested)
            rendered_html = raw_html.replace("{{CHARACTER}}", slot_content)
            with open(html_file, "w", encoding="utf-8") as f:
                f.write(rendered_html)

            # Attempt render
            try:
                tr0 = time.perf_counter()
                self._render_html_to_mp4(
                    html_path=html_file,
                    out_path=out_path,
                    duration_s=duration_s,
                    fps=fps,
                    width=width,
                    height=height,
                    timeout_s=self.render_timeout_s,
                )
                render_time_s += time.perf_counter() - tr0
                return rendered_html
            except Exception as first_err:
                render_time_s += time.perf_counter() - tr0
                err_msg = str(first_err)
                if "render timed out" in err_msg.lower():
                    raise RuntimeError(f"Scene {scene_id} render timed out: {err_msg}") from first_err

                # Feedback error and retry once
                retry_slot_note = (
                    "the token {{CHARACTER}} is placed in your wrapper, " if want_character else ""
                )
                retry_messages = list(messages)
                retry_messages.append({"role": "assistant", "content": json.dumps({"html": raw_html})})
                retry_messages.append({
                    "role": "user",
                    "content": (
                        f"The previous HTML failed to render properly with error:\n{err_msg}\n\n"
                        "Please fix the code. Ensure window.renderFrame(t_seconds) is defined as a global function on window, "
                        f"no external URLs are referenced, {retry_slot_note}and syntax is valid. "
                        "Return the corrected HTML in { 'html': '...' }."
                    ),
                })

                t1 = time.perf_counter()
                resp2 = complete(
                    agent="video_gen",
                    messages=retry_messages,
                    json_schema=SCENE_HTML_SCHEMA,
                )
                llm_time_s += time.perf_counter() - t1
                html_data2 = resp2.data if isinstance(resp2.data, dict) else json.loads(resp2.text)
                raw_html2 = html_data2.get("html", "")
                rendered_html2 = raw_html2.replace("{{CHARACTER}}", slot_content)

                with open(html_file, "w", encoding="utf-8") as f:
                    f.write(rendered_html2)

                try:
                    tr1 = time.perf_counter()
                    self._render_html_to_mp4(
                        html_path=html_file,
                        out_path=out_path,
                        duration_s=duration_s,
                        fps=fps,
                        width=width,
                        height=height,
                        timeout_s=self.render_timeout_s,
                    )
                    render_time_s += time.perf_counter() - tr1
                    return rendered_html2
                except Exception as second_err:
                    render_time_s += time.perf_counter() - tr1
                    if "render timed out" in str(second_err).lower():
                        raise RuntimeError(f"Scene {scene_id} render timed out: {second_err}") from second_err
                    raise RuntimeError(
                        f"Scene {scene_id} HTML animation failed rendering after retry: {second_err}"
                    ) from second_err
        finally:
            with self._timings_lock:
                self.last_scene_timings[scene_id] = {
                    "llm_time_s": round(llm_time_s, 3),
                    "render_time_s": round(render_time_s, 3),
                }

    def _render_html_to_mp4(
        self,
        html_path: Path,
        out_path: Path,
        duration_s: float,
        fps: int,
        width: int,
        height: int,
        timeout_s: float = RENDER_TIMEOUT_S,
    ) -> None:
        """Render HTML frame-by-frame via Playwright and pipe JPEG bytes to FFmpeg.

        Includes a watchdog timer to terminate browser and FFmpeg if timeout_s is exceeded.
        """
        out_path = Path(out_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()

        total_frames = max(1, int(round(duration_s * fps)))
        stderr_log_path = out_path.with_suffix(".ffmpeg.log")

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            ffmpeg_proc: Optional[subprocess.Popen] = None
            watchdog_fired = False

            def _on_watchdog_timeout():
                nonlocal watchdog_fired
                watchdog_fired = True
                try:
                    browser.close()
                except Exception:
                    pass
                if ffmpeg_proc and ffmpeg_proc.poll() is None:
                    try:
                        ffmpeg_proc.kill()
                    except Exception:
                        pass

            watchdog_timer = threading.Timer(timeout_s, _on_watchdog_timeout)
            watchdog_timer.daemon = True
            watchdog_timer.start()

            try:
                page = browser.new_page(viewport={"width": width, "height": height})

                page_errors: List[str] = []
                page.on("pageerror", lambda err: page_errors.append(str(err)))

                def on_console(msg):
                    if msg.type == "error":
                        text = msg.text
                        if "net::ERR_" in text or "Failed to load resource" in text:
                            return
                        page_errors.append(text)

                page.on("console", on_console)

                # Sandbox: block all non-file/data requests
                def handle_route(route):
                    url = route.request.url.lower()
                    if url.startswith("file:") or url.startswith("data:") or url.startswith("about:"):
                        route.continue_()
                    else:
                        route.abort()

                page.route("**/*", handle_route)

                # Load HTML file
                file_url = html_path.resolve().as_uri()
                page.goto(file_url, wait_until="load", timeout=15000)

                # Verify renderFrame contract BEFORE spawning FFmpeg
                has_render_frame = page.evaluate("typeof window.renderFrame === 'function'")
                if not has_render_frame:
                    raise ValueError(
                        f"Render contract violated: window.renderFrame(t_seconds) is not defined in {html_path.name}"
                    )

                if page_errors:
                    raise RuntimeError(f"JavaScript errors during initial load: {'; '.join(page_errors)}")

                # Spawn FFmpeg encoder process
                ffmpeg_cmd = [
                    ffmpeg_exe,
                    "-y",
                    "-f", "image2pipe",
                    "-vcodec", "mjpeg",
                    "-r", str(fps),
                    "-i", "-",
                    "-c:v", "libx264",
                    "-pix_fmt", "yuv420p",
                    "-preset", "veryfast",
                    "-s", f"{width}x{height}",
                    str(out_path),
                ]

                with open(stderr_log_path, "w", encoding="utf-8") as stderr_f:
                    ffmpeg_proc = subprocess.Popen(
                        ffmpeg_cmd,
                        stdin=subprocess.PIPE,
                        stdout=subprocess.DEVNULL,
                        stderr=stderr_f,
                    )

                    for frame_idx in range(total_frames):
                        if watchdog_fired:
                            raise TimeoutError(f"render timed out (exceeded {timeout_s}s limit)")

                        t_seconds = frame_idx / float(fps)
                        page.evaluate(
                            """(t) => {
                                if (typeof window.renderFrame === 'function') {
                                    window.renderFrame(t);
                                }
                                if (document.getAnimations) {
                                    const anims = document.getAnimations();
                                    for (let i = 0; i < anims.length; i++) {
                                        anims[i].pause();
                                        anims[i].currentTime = t * 1000;
                                    }
                                }
                            }""",
                            t_seconds,
                        )

                        if page_errors:
                            raise RuntimeError(
                                f"JavaScript error at t={t_seconds}s: {'; '.join(page_errors)}"
                            )

                        jpeg_bytes = page.screenshot(type="jpeg", quality=95)
                        ffmpeg_proc.stdin.write(jpeg_bytes)

                    ffmpeg_proc.stdin.close()
                    ffmpeg_proc.wait()

                if ffmpeg_proc.returncode != 0:
                    err_output = ""
                    if stderr_log_path.exists():
                        err_output = stderr_log_path.read_text(encoding="utf-8", errors="replace")
                    raise RuntimeError(f"FFmpeg render failed (code {ffmpeg_proc.returncode}): {err_output}")

                if stderr_log_path.exists():
                    try:
                        stderr_log_path.unlink()
                    except Exception:
                        pass

            except Exception as e:
                if watchdog_fired:
                    raise TimeoutError(f"render timed out (exceeded {timeout_s}s limit)") from e
                raise
            finally:
                watchdog_timer.cancel()
                if ffmpeg_proc and ffmpeg_proc.stdin and not ffmpeg_proc.stdin.closed:
                    try:
                        ffmpeg_proc.stdin.close()
                    except Exception:
                        pass
                if ffmpeg_proc and ffmpeg_proc.poll() is None:
                    try:
                        ffmpeg_proc.kill()
                    except Exception:
                        pass
                try:
                    browser.close()
                except Exception:
                    pass


# Register canonical engine
register_provider("ai_code", AICodeProvider)
