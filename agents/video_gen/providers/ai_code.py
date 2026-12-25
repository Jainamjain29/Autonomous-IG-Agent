"""AI Code animation engine: AI-coded HTML/CSS/SVG animations rendered via Playwright."""
from __future__ import annotations

import base64
import html
import io
import json
import mimetypes
import os
import re
import subprocess
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import unquote, urlsplit
from urllib.request import url2pathname

import imageio_ffmpeg
from playwright.sync_api import sync_playwright

try:
    from PIL import Image, ImageChops, ImageStat
except ImportError:  # pragma: no cover - fallback uses ffmpeg
    Image = None  # type: ignore[assignment]
    ImageChops = None  # type: ignore[assignment]
    ImageStat = None  # type: ignore[assignment]

from core.contracts import CharacterModel as SpecCharacterModel
from core.llm import complete
from core.llm.providers import LLMQuotaExhaustedError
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


_LEFTOVER_CHAR_TOKEN_RE = re.compile(r"\{\{CHAR(?:ACTER|_[A-Za-z0-9_]+)\}\}")
CHARACTER_ASPECT_DISTORTION_MAX = 0.15


def make_character_token(char_id: str) -> str:
    """Return unique HTML placeholder token {{CHAR_<SAFE_ID>}} for a character ID."""
    safe = re.sub(r"[^A-Za-z0-9]+", "_", str(char_id or "").strip()).strip("_").upper() or "CHAR"
    return f"{{{{CHAR_{safe}}}}}"


def _parse_spec_characters(raw_chars: Any) -> List[SpecCharacterModel]:
    """Normalize a list of SpecCharacterModel objects or dicts into SpecCharacterModel instances."""
    parsed: List[SpecCharacterModel] = []
    if not isinstance(raw_chars, list):
        return parsed
    for item in raw_chars:
        if isinstance(item, SpecCharacterModel):
            parsed.append(item)
        elif isinstance(item, dict):
            parsed.append(SpecCharacterModel.from_dict(item))
    return parsed


def _resolve_local_image_path(raw_path: str, run_dir: Optional[Path]) -> Optional[Path]:
    """Resolve an absolute or run-dir-relative image path if it exists on disk."""
    raw = str(raw_path or "").strip()
    if not raw:
        return None
    candidate = Path(raw)
    if candidate.is_file():
        return candidate.resolve()
    if run_dir is not None:
        rel = run_dir / candidate
        if rel.is_file():
            return rel.resolve()
    return None


def _guess_image_mime(path: Path, explicit_mime: Optional[str] = None) -> str:
    """Determine MIME type for an image file."""
    if explicit_mime and str(explicit_mime).strip().startswith("image/"):
        return str(explicit_mime).strip()
    ext = path.suffix.lower().lstrip(".")
    if ext in ("jpg", "jpeg"):
        return "image/jpeg"
    if ext in ("png", "webp", "gif", "svg"):
        return "image/svg+xml" if ext == "svg" else f"image/{ext}"
    guessed, _ = mimetypes.guess_type(str(path))
    return guessed if guessed and guessed.startswith("image/") else "image/png"


def build_character_img_tag(
    char_id: str,
    char_name: str,
    img_path: Path,
    mime_type: Optional[str] = None,
) -> str:
    """Embed a character image file as a base64 data URI <img> preserving aspect ratio."""
    mime = _guess_image_mime(img_path, mime_type)
    b64_data = base64.b64encode(img_path.read_bytes()).decode("ascii")
    data_uri = f"data:{mime};base64,{b64_data}"
    safe_id = html.escape(str(char_id), quote=True)
    safe_alt = html.escape(str(char_name or char_id), quote=True)
    return (
        f'<img src="{data_uri}" '
        f'data-role="character" data-character-id="{safe_id}" '
        f'style="width:100%;height:100%;object-fit:contain;display:block;" '
        f'alt="{safe_alt}" />'
    )


def apply_character_tokens(raw_html: str, token_map: Dict[str, str]) -> str:
    """Replace planned character tokens and strip any leftover {{CHAR_...}} / {{CHARACTER}} tokens."""
    rendered = raw_html
    for token, replacement in token_map.items():
        rendered = rendered.replace(token, replacement)
    return _LEFTOVER_CHAR_TOKEN_RE.sub("", rendered)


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


# ---------------------------------------------------------------------------
# Scene layout & motion verification (1080x1920 vertical 9:16 safe zones)
# ---------------------------------------------------------------------------

SAFE_X_MIN = 65.0
SAFE_X_MAX = 960.0
SAFE_Y_MIN = 270.0
SAFE_Y_MAX = 1080.0
SUBTITLE_Y_MIN = 1080.0
SUBTITLE_Y_MAX = 1250.0
MIN_FONT_SIZE_PX = 64.0
MAX_VISIBLE_WORDS = 4
SQUASH_RATIO_MIN = 0.20
SQUASH_MIN_NATURAL_PX = 20.0
MAX_STATIC_DURATION_S = 1.0
MOTION_STEP_S = 0.5
MOTION_DIFF_THRESHOLD = 0.5
MAX_LAYOUT_REPAIRS = 2
_LAYOUT_FLOAT_TOL = 0.5
_LAYOUT_SAMPLE_FRACTIONS: Tuple[Tuple[float, str], ...] = (
    (0.10, "10%"),
    (0.50, "50%"),
    (0.90, "90%"),
)

_LAYOUT_INSPECT_JS = r"""
(cfg) => {
    const SAFE_X_MIN = cfg.safeXMin;
    const SAFE_X_MAX = cfg.safeXMax;
    const SAFE_Y_MIN = cfg.safeYMin;
    const SAFE_Y_MAX = cfg.safeYMax;
    const SUB_Y_MIN = cfg.subYMin;
    const SUB_Y_MAX = cfg.subYMax;
    const MIN_FONT = cfg.minFont;
    const MAX_WORDS = cfg.maxWords;
    const SQUASH_MIN = cfg.squashMin;
    const SQUASH_NAT = cfg.squashNat;
    const TOL = cfg.tol;
    const VIEW_W = cfg.viewW;
    const VIEW_H = cfg.viewH;
    const EXPECTED_CHAR_IDS = Array.isArray(cfg.expectedCharIds) ? cfg.expectedCharIds : [];
    const CHAR_ASPECT_MAX = typeof cfg.charAspectMax === 'number' ? cfg.charAspectMax : 0.15;

    const SKIP_TAGS = new Set([
        'html', 'body', 'head', 'script', 'style', 'meta', 'link',
        'title', 'noscript', 'template', 'br', 'wbr',
        'defs', 'clippath', 'mask', 'pattern', 'lineargradient',
        'radialgradient', 'stop', 'filter', 'symbol', 'desc', 'metadata',
        'feflood', 'fegaussianblur', 'feoffset', 'femerge', 'femergenode',
        'fecomponenttransfer', 'fefunca', 'fefuncr', 'fefuncg', 'fefuncb',
        'feblend', 'fecolormatrix', 'fecomposite', 'femorphology'
    ]);
    const SVG_CONTAINER_TAGS = new Set(['svg', 'g', 'a']);
    const SVG_GRAPHIC_TAGS = new Set([
        'path', 'circle', 'ellipse', 'rect', 'polygon', 'polyline',
        'line', 'image', 'use', 'text', 'tspan'
    ]);
    const REPLACED_TAGS = new Set([
        'img', 'canvas', 'video', 'iframe', 'object', 'embed',
        'input', 'button', 'textarea', 'select'
    ]);

    function parseAlpha(colorStr) {
        if (!colorStr) return 0;
        const s = String(colorStr).trim().toLowerCase();
        if (s === 'none' || s === 'transparent') return 0;
        if (s.startsWith('url(')) return 1;
        const rgba = s.match(/rgba?\(\s*[^,]+,\s*[^,]+,\s*[^,]+(?:,\s*([0-9.]+))?\s*\)/);
        if (rgba) {
            return rgba[1] === undefined ? 1 : parseFloat(rgba[1]);
        }
        const slash = s.match(/\/\s*([0-9.]+)(%?)\s*\)/);
        if (slash) {
            const v = parseFloat(slash[1]);
            return slash[2] === '%' ? v / 100 : v;
        }
        return 1;
    }

    function getEffectiveStyleInfo(el) {
        let opacity = 1.0;
        let cur = el;
        while (cur && cur.nodeType === 1) {
            const cs = window.getComputedStyle(cur);
            if (cs.display === 'none' || cs.visibility === 'hidden' || cs.visibility === 'collapse') {
                return { visibleByStyle: false, opacity: 0.0 };
            }
            const op = parseFloat(cs.opacity);
            if (!Number.isNaN(op)) {
                opacity *= op;
            }
            cur = cur.parentElement;
        }
        return { visibleByStyle: opacity > 0.05, opacity };
    }

    function parseCssTransformScale(el) {
        let sx = 1.0;
        let sy = 1.0;
        let has3d = false;
        let cur = el;
        while (cur && cur.nodeType === 1) {
            const tr = window.getComputedStyle(cur).transform;
            if (tr && tr !== 'none') {
                if (tr.startsWith('matrix3d(')) {
                    has3d = true;
                    const parts = tr.slice(9, -1).split(',').map(parseFloat);
                    if (parts.length === 16 && parts.every(n => !Number.isNaN(n))) {
                        sx *= Math.hypot(parts[0], parts[1], parts[2]);
                        sy *= Math.hypot(parts[4], parts[5], parts[6]);
                    }
                } else if (tr.startsWith('matrix(')) {
                    const parts = tr.slice(7, -1).split(',').map(parseFloat);
                    if (parts.length === 6 && parts.every(n => !Number.isNaN(n))) {
                        sx *= Math.hypot(parts[0], parts[1]);
                        sy *= Math.hypot(parts[2], parts[3]);
                    }
                }
            }
            cur = cur.parentElement;
        }
        return { sx, sy, has3d };
    }

    function hasVisiblePaint(el, cs) {
        const tag = el.tagName.toLowerCase();
        const isSvg = el instanceof SVGElement;
        if (isSvg) {
            if (SVG_CONTAINER_TAGS.has(tag)) return false;
            if (!SVG_GRAPHIC_TAGS.has(tag)) return false;
            if (tag === 'image' || tag === 'use') return true;
            const fillAlpha = parseAlpha(cs.fill);
            const strokeAlpha = parseAlpha(cs.stroke);
            const sw = parseFloat(cs.strokeWidth) || 0;
            return fillAlpha > 0.05 || (strokeAlpha > 0.05 && sw > 0);
        }
        if (REPLACED_TAGS.has(tag)) return true;
        if (parseAlpha(cs.backgroundColor) > 0.05) return true;
        if (cs.backgroundImage && cs.backgroundImage !== 'none') return true;
        if (cs.boxShadow && cs.boxShadow !== 'none') return true;
        const borderSides = ['Top', 'Right', 'Bottom', 'Left'];
        for (const side of borderSides) {
            const bw = parseFloat(cs['border' + side + 'Width']) || 0;
            const bs = cs['border' + side + 'Style'];
            const bc = parseAlpha(cs['border' + side + 'Color']);
            if (bw > 0 && bs && bs !== 'none' && bc > 0.05) return true;
        }
        const ow = parseFloat(cs.outlineWidth) || 0;
        if (ow > 0 && cs.outlineStyle && cs.outlineStyle !== 'none' && parseAlpha(cs.outlineColor) > 0.05) {
            return true;
        }
        return false;
    }

    function elLabel(el) {
        const tag = el.tagName.toLowerCase();
        const id = el.id ? '#' + el.id : '';
        const cls = (typeof el.className === 'string' && el.className.trim())
            ? '.' + el.className.trim().split(/\s+/)[0]
            : '';
        return '<' + tag + id + cls + '>';
    }

    function isBackground(el) {
        return el.closest && el.closest('[data-role="background"]') !== null;
    }

    function countWords(text) {
        const trimmed = (text || '').trim();
        if (!trimmed) return 0;
        return trimmed.split(/\s+/).filter(Boolean).length;
    }

    const allEls = Array.from(document.querySelectorAll('*'));
    const elIndex = new Map();
    for (let i = 0; i < allEls.length; i++) {
        elIndex.set(allEls[i], i);
    }

    // 1. Visible text check
    let totalWords = 0;
    const textSnippets = [];
    const textIssues = [];

    function inspectTextElement(el, text, rect, fontSize) {
        const words = countWords(text);
        if (words <= 0) return;
        totalWords += words;
        const compact = text.trim().replace(/\s+/g, ' ');
        textSnippets.push(compact);
        const snippet = compact.length > 32 ? compact.slice(0, 29) + '...' : compact;

        if (fontSize < MIN_FONT - TOL) {
            textIssues.push({
                kind: 'font_size',
                msg: `text "${snippet}" (${elLabel(el)}) font-size ${fontSize.toFixed(1)}px < ${MIN_FONT.toFixed(0)}px`
            });
        }
        if (
            rect.left < SAFE_X_MIN - TOL ||
            rect.right > SAFE_X_MAX + TOL ||
            rect.top < SAFE_Y_MIN - TOL ||
            rect.bottom > SAFE_Y_MAX + TOL
        ) {
            textIssues.push({
                kind: 'bounds',
                msg: `text "${snippet}" (${elLabel(el)}) bounds (${rect.left.toFixed(0)},${rect.top.toFixed(0)})-(${rect.right.toFixed(0)},${rect.bottom.toFixed(0)}) outside safe text zone x=${SAFE_X_MIN.toFixed(0)}..${SAFE_X_MAX.toFixed(0)}, y=${SAFE_Y_MIN.toFixed(0)}..${SAFE_Y_MAX.toFixed(0)}`
            });
        }
    }

    for (const el of allEls) {
        const tag = el.tagName.toLowerCase();
        if (SKIP_TAGS.has(tag)) continue;

        const isSvg = el instanceof SVGElement;
        if (isSvg && tag !== 'text' && tag !== 'tspan') continue;

        const styleInfo = getEffectiveStyleInfo(el);
        if (!styleInfo.visibleByStyle) continue;

        const cs = window.getComputedStyle(el);
        const baseFont = parseFloat(cs.fontSize) || 0;

        if (isSvg) {
            // Collect direct non-empty text nodes only to avoid double-counting <tspan> inside <text>
            let directText = '';
            for (const node of el.childNodes) {
                if (node.nodeType === 3 && node.nodeValue && node.nodeValue.trim()) {
                    directText += ' ' + node.nodeValue.trim();
                }
            }
            if (!directText.trim()) continue;
            const rect = el.getBoundingClientRect();
            if (rect.width <= TOL || rect.height <= TOL) continue;

            let effFont = baseFont;
            if (typeof el.getScreenCTM === 'function') {
                const ctm = el.getScreenCTM();
                if (ctm) {
                    const sx = Math.hypot(ctm.a, ctm.b);
                    const sy = Math.hypot(ctm.c, ctm.d);
                    effFont = baseFont * Math.min(sx, sy);
                } else {
                    effFont = 0;
                }
            }
            inspectTextElement(el, directText, rect, effFont);
        } else {
            const trScale = parseCssTransformScale(el);
            const effScale = Math.min(trScale.sx, trScale.sy);
            const effFont = baseFont * effScale;

            for (const node of el.childNodes) {
                if (node.nodeType !== 3) continue;
                const val = node.nodeValue;
                if (!val || !val.trim()) continue;
                const range = document.createRange();
                range.selectNodeContents(node);
                const rect = range.getBoundingClientRect();
                if (rect.width <= TOL || rect.height <= TOL) continue;
                inspectTextElement(el, val, rect, effFont);
            }
        }
    }

    // 2. Main subject check ([data-role="subject"])
    const subjects = Array.from(document.querySelectorAll('[data-role="subject"]'));
    let visibleSubjectCount = 0;
    const subjectIssues = [];
    for (const s of subjects) {
        const styleInfo = getEffectiveStyleInfo(s);
        if (!styleInfo.visibleByStyle) continue;
        const rect = s.getBoundingClientRect();
        if (rect.width <= TOL || rect.height <= TOL) continue;
        visibleSubjectCount += 1;
        if (rect.top < SAFE_Y_MIN - TOL || rect.bottom > SAFE_Y_MAX + TOL) {
            subjectIssues.push(
                `[data-role="subject"] (${elLabel(s)}) y=${rect.top.toFixed(0)}..${rect.bottom.toFixed(0)} outside required y=${SAFE_Y_MIN.toFixed(0)}..${SAFE_Y_MAX.toFixed(0)}`
            );
        }
    }

    // 3. Subtitle reserve zone check (y=1080..1250)
    const subtitleIssues = [];
    for (const el of allEls) {
        const tag = el.tagName.toLowerCase();
        if (SKIP_TAGS.has(tag)) continue;
        if (isBackground(el)) continue;

        const styleInfo = getEffectiveStyleInfo(el);
        if (!styleInfo.visibleByStyle) continue;

        const cs = window.getComputedStyle(el);
        if (!hasVisiblePaint(el, cs)) continue;

        const rect = el.getBoundingClientRect();
        if (rect.width <= TOL || rect.height <= TOL) continue;
        if (rect.right <= TOL || rect.left >= VIEW_W - TOL) continue;

        if (rect.bottom > SUB_Y_MIN + TOL && rect.top < SUB_Y_MAX - TOL) {
            subtitleIssues.push(
                `non-background element ${elLabel(el)} enters subtitle zone y=${SUB_Y_MIN.toFixed(0)}..${SUB_Y_MAX.toFixed(0)} (y=${rect.top.toFixed(0)}..${rect.bottom.toFixed(0)})`
            );
        }
    }

    // 4. Collect element metrics for squash detection
    const squashEntries = [];
    for (const el of allEls) {
        const tag = el.tagName.toLowerCase();
        if (SKIP_TAGS.has(tag)) continue;
        if (isBackground(el)) continue;
        if (tag === 'text' || tag === 'tspan') continue;

        const styleInfo = getEffectiveStyleInfo(el);
        if (styleInfo.opacity <= 0.05) continue;

        const isSvg = el instanceof SVGElement;
        if (isSvg && tag === 'svg') continue;
        if (isSvg && SVG_CONTAINER_TAGS.has(tag) && el.getAttribute('data-role') !== 'subject') {
            // Check container <g> only if it directly carries a transform scale
            const ctm = typeof el.getScreenCTM === 'function' ? el.getScreenCTM() : null;
            const svg = el.ownerSVGElement;
            const sctm = (svg && typeof svg.getScreenCTM === 'function') ? svg.getScreenCTM() : null;
            const hasAttrTr = el.hasAttribute('transform');
            const cssTr = window.getComputedStyle(el).transform;
            if (!hasAttrTr && (!cssTr || cssTr === 'none')) continue;
            if (!ctm && sctm) {
                // Singular transform on group!
            } else if (!ctm || !sctm) {
                continue;
            }
        }

        const cs = window.getComputedStyle(el);
        if (!isSvg && !hasVisiblePaint(el, cs) && el.getAttribute('data-role') !== 'subject') {
            continue;
        }
        if (isSvg && !SVG_CONTAINER_TAGS.has(tag) && !hasVisiblePaint(el, cs)) {
            continue;
        }

        const rect = el.getBoundingClientRect();
        let natW = 0, natH = 0;
        let relSx = 1.0, relSy = 1.0;
        let measW = rect.width, measH = rect.height;
        let has3d = false;
        let singular = false;

        if (isSvg) {
            let bbox = null;
            try {
                bbox = el.getBBox();
            } catch (e) {
                continue;
            }
            if (!bbox) continue;
            const svg = el.ownerSVGElement;
            const sctm = (svg && typeof svg.getScreenCTM === 'function') ? svg.getScreenCTM() : null;
            const baseSx = sctm ? Math.hypot(sctm.a, sctm.b) : 1.0;
            const baseSy = sctm ? Math.hypot(sctm.c, sctm.d) : 1.0;
            natW = bbox.width * baseSx;
            natH = bbox.height * baseSy;
            if (natW < SQUASH_NAT && natH < SQUASH_NAT) continue;

            const ctm = typeof el.getScreenCTM === 'function' ? el.getScreenCTM() : null;
            if (!ctm) {
                singular = true;
                relSx = natW >= SQUASH_NAT ? (rect.width / natW) : 1.0;
                relSy = natH >= SQUASH_NAT ? (rect.height / natH) : 1.0;
            } else {
                const elSx = Math.hypot(ctm.a, ctm.b);
                const elSy = Math.hypot(ctm.c, ctm.d);
                relSx = baseSx > 0 ? elSx / baseSx : 1.0;
                relSy = baseSy > 0 ? elSy / baseSy : 1.0;
            }
            measW = bbox.width * (ctm ? Math.hypot(ctm.a, ctm.b) : 0);
            measH = bbox.height * (ctm ? Math.hypot(ctm.c, ctm.d) : 0);
        } else {
            natW = el.offsetWidth;
            natH = el.offsetHeight;
            if (natW < SQUASH_NAT && natH < SQUASH_NAT) continue;
            const tr = parseCssTransformScale(el);
            relSx = tr.sx;
            relSy = tr.sy;
            has3d = tr.has3d;
            measW = has3d ? rect.width : (natW * relSx);
            measH = has3d ? rect.height : (natH * relSy);
        }

        // Track ancestor indices so we can report only outermost squashed element per subtree
        const ancestorIndices = [];
        let p = el.parentElement;
        while (p && elIndex.has(p)) {
            ancestorIndices.push(elIndex.get(p));
            p = p.parentElement;
        }

        squashEntries.push({
            idx: elIndex.get(el),
            label: elLabel(el),
            opacity: styleInfo.opacity,
            natW,
            natH,
            relSx,
            relSy,
            measW,
            measH,
            rectW: rect.width,
            rectH: rect.height,
            has3d,
            singular,
            ancestors: ancestorIndices
        });
    }

    // 5. Planned multi-character checks ([data-character-id="<id>"])
    const characterIssues = [];
    function hasDirectVisibleText(node) {
        if (!node || !node.childNodes) return false;
        for (const child of node.childNodes) {
            if (child.nodeType === 3 && child.nodeValue && child.nodeValue.trim()) {
                return true;
            }
        }
        return false;
    }

    if (EXPECTED_CHAR_IDS.length > 0) {
        const charEls = Array.from(document.querySelectorAll('[data-character-id]'));
        for (const cid of EXPECTED_CHAR_IDS) {
            const matches = charEls.filter(e => e.getAttribute('data-character-id') === cid);
            if (matches.length === 0) {
                characterIssues.push(`character "${cid}" is missing from DOM (expected [data-character-id="${cid}"])`);
                continue;
            }
            const el = matches[0];
            const styleInfo = getEffectiveStyleInfo(el);
            const rect = el.getBoundingClientRect();
            if (!styleInfo.visibleByStyle || rect.width <= TOL || rect.height <= TOL) {
                characterIssues.push(
                    `character "${cid}" is not visible (opacity=${styleInfo.opacity.toFixed(2)}, size=${rect.width.toFixed(0)}x${rect.height.toFixed(0)})`
                );
                continue;
            }
            // Safe area check: x=65..960, y=270..1080
            if (
                rect.left < SAFE_X_MIN - TOL ||
                rect.right > SAFE_X_MAX + TOL ||
                rect.top < SAFE_Y_MIN - TOL ||
                rect.bottom > SAFE_Y_MAX + TOL
            ) {
                characterIssues.push(
                    `character "${cid}" bounds (${rect.left.toFixed(0)},${rect.top.toFixed(0)})-(${rect.right.toFixed(0)},${rect.bottom.toFixed(0)}) outside safe area x=${SAFE_X_MIN.toFixed(0)}..${SAFE_X_MAX.toFixed(0)}, y=${SAFE_Y_MIN.toFixed(0)}..${SAFE_Y_MAX.toFixed(0)}`
                );
            }
            // Natural aspect ratio preservation check (<= 15% distortion)
            const tag = el.tagName.toLowerCase();
            const cs = window.getComputedStyle(el);
            if (tag === 'img' && el.naturalWidth > 0 && el.naturalHeight > 0) {
                const tr = parseCssTransformScale(el);
                const scaleRatio = tr.sy > 0 ? (tr.sx / tr.sy) : 1.0;
                const scaleDistortion = Math.abs(scaleRatio - 1.0);
                if (scaleDistortion > CHAR_ASPECT_MAX) {
                    characterIssues.push(
                        `character "${cid}" aspect ratio distorted by ${(scaleDistortion * 100).toFixed(1)}% via transform scale (${tr.sx.toFixed(2)}x${tr.sy.toFixed(2)}, max ${(CHAR_ASPECT_MAX * 100).toFixed(0)}%)`
                    );
                } else {
                    const objFit = (cs.objectFit || 'fill').toLowerCase();
                    if (objFit !== 'contain' && objFit !== 'scale-down' && objFit !== 'cover') {
                        const natRatio = el.naturalWidth / el.naturalHeight;
                        const renRatio = rect.width / rect.height;
                        const distortion = Math.abs(renRatio - natRatio) / natRatio;
                        if (distortion > CHAR_ASPECT_MAX) {
                            characterIssues.push(
                                `character "${cid}" aspect ratio distorted by ${(distortion * 100).toFixed(1)}% (rendered ${renRatio.toFixed(2)} vs natural ${natRatio.toFixed(2)}, object-fit=${objFit}, max ${(CHAR_ASPECT_MAX * 100).toFixed(0)}%)`
                            );
                        }
                    }
                }
            }
            // Occlusion check at center point
            const cx = rect.left + rect.width / 2;
            const cy = rect.top + rect.height / 2;
            if (cx < 0 || cx > VIEW_W || cy < 0 || cy > VIEW_H) {
                characterIssues.push(
                    `character "${cid}" center (${cx.toFixed(0)},${cy.toFixed(0)}) is outside viewport ${VIEW_W}x${VIEW_H}`
                );
            } else {
                const stack = typeof document.elementsFromPoint === 'function'
                    ? document.elementsFromPoint(cx, cy)
                    : (document.elementFromPoint(cx, cy) ? [document.elementFromPoint(cx, cy)] : []);
                let blocker = null;
                for (const candidate of stack) {
                    if (candidate === el || el.contains(candidate)) {
                        break;
                    }
                    if (candidate.contains && candidate.contains(el)) {
                        continue;
                    }
                    const cStyle = getEffectiveStyleInfo(candidate);
                    if (!cStyle.visibleByStyle) {
                        continue;
                    }
                    const cCs = window.getComputedStyle(candidate);
                    if (hasVisiblePaint(candidate, cCs) || hasDirectVisibleText(candidate)) {
                        blocker = candidate;
                        break;
                    }
                }
                if (blocker) {
                    characterIssues.push(
                        `character "${cid}" is covered/occluded by ${elLabel(blocker)} at center (${cx.toFixed(0)},${cy.toFixed(0)})`
                    );
                }
            }
        }
    }

    return {
        totalWords,
        textPreview: textSnippets.join(' '),
        textIssues,
        visibleSubjectCount,
        subjectIssues,
        subtitleIssues,
        squashEntries,
        characterIssues
    };
}
"""


def _decode_grayscale_thumb(jpeg_bytes: bytes, size: Tuple[int, int] = (108, 192)) -> bytes:
    """Decode JPEG bytes into a small raw grayscale byte buffer for motion diffing."""
    if Image is not None:
        with Image.open(io.BytesIO(jpeg_bytes)) as img:
            gray = img.convert("L").resize(size)
            return gray.tobytes()

    # Fallback: decode via FFmpeg rawvideo grayscale pipe
    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    cmd = [
        ffmpeg_exe,
        "-loglevel", "error",
        "-f", "mjpeg",
        "-i", "-",
        "-vf", f"scale={size[0]}:{size[1]},format=gray",
        "-f", "rawvideo",
        "-",
    ]
    proc = subprocess.run(cmd, input=jpeg_bytes, capture_output=True, check=True)
    return proc.stdout


def _mean_abs_diff_bytes(buf_a: bytes, buf_b: bytes) -> float:
    """Compute mean absolute difference (0..255 scale) between two equal-length byte buffers."""
    if not buf_a or not buf_b:
        return 0.0
    n = min(len(buf_a), len(buf_b))
    if Image is not None and ImageChops is not None and ImageStat is not None and n == len(buf_a) == len(buf_b):
        img_a = Image.frombytes("L", (n, 1), buf_a)
        img_b = Image.frombytes("L", (n, 1), buf_b)
        return float(ImageStat.Stat(ImageChops.difference(img_a, img_b)).mean[0])
    total = 0
    for i in range(n):
        diff = buf_a[i] - buf_b[i]
        total += diff if diff >= 0 else -diff
    return total / float(n)


_CHROMIUM_ENV_ALLOWLIST = frozenset(
    {
        "PATH",
        "HOME",
        "TMPDIR",
        "TEMP",
        "TMP",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "DISPLAY",
        "XDG_RUNTIME_DIR",
        "XDG_CACHE_HOME",
        "FONTCONFIG_PATH",
        "LD_LIBRARY_PATH",
        "SYSTEMROOT",
        "WINDIR",
        "USERPROFILE",
        "LOCALAPPDATA",
        "APPDATA",
        "PLAYWRIGHT_BROWSERS_PATH",
        "DBUS_SESSION_BUS_ADDRESS",
    }
)
_FORBIDDEN_ENV_PREFIXES = ("SUPABASE_", "GITHUB_", "META_", "IG_")
_FORBIDDEN_ENV_EXACT = frozenset({"SETTINGS_MASTER_KEY"})
_FORBIDDEN_ENV_SUBSTRINGS = (
    "KEY",
    "SECRET",
    "TOKEN",
    "PASSWORD",
    "CREDENTIAL",
    "AUTH",
)


def _minimal_chromium_env(base_env: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """Return a minimal allowlisted environment dict for headless Chromium."""
    source = os.environ if base_env is None else base_env
    sanitized: Dict[str, str] = {}
    for raw_key, raw_val in source.items():
        if not isinstance(raw_key, str):
            continue
        upper_key = raw_key.upper()
        if upper_key not in _CHROMIUM_ENV_ALLOWLIST:
            continue
        if upper_key in _FORBIDDEN_ENV_EXACT:
            continue
        if upper_key.startswith(_FORBIDDEN_ENV_PREFIXES):
            continue
        if any(sub in upper_key for sub in _FORBIDDEN_ENV_SUBSTRINGS):
            continue
        sanitized[raw_key] = str(raw_val)
    return sanitized


def _canonical_file_uri(raw_url: str) -> Optional[str]:
    """Return a canonical resolved file:// URI, or None if invalid or unsafe."""
    if not isinstance(raw_url, str) or not raw_url.strip():
        return None
    if "?" in raw_url or "#" in raw_url:
        return None
    try:
        parts = urlsplit(raw_url)
    except ValueError:
        return None
    if parts.scheme.lower() != "file":
        return None
    if parts.netloc:
        return None
    if not parts.path or parts.path.endswith("/"):
        return None
    unquoted_raw = unquote(parts.path)
    if "\x00" in unquoted_raw or "\\" in unquoted_raw:
        return None
    if any(seg == ".." for seg in unquoted_raw.split("/")):
        return None
    try:
        local_path = url2pathname(parts.path)
        if "\x00" in local_path:
            return None
        return Path(local_path).resolve().as_uri()
    except (ValueError, OSError):
        return None


def _is_allowed_scene_url(raw_url: str, allowed_scene_uri: str) -> bool:
    """Allow only the exact scene HTML file URI, data: URLs, and about:blank."""
    if not isinstance(raw_url, str):
        return False
    stripped = raw_url.strip()
    if not stripped:
        return False
    try:
        parts = urlsplit(stripped)
    except ValueError:
        return False
    scheme = parts.scheme.lower()
    if scheme == "data":
        return True
    if scheme == "about":
        return (
            not parts.netloc
            and parts.path.lower() == "blank"
            and "?" not in stripped
            and "#" not in stripped
        )
    if scheme == "file":
        canonical_allowed = _canonical_file_uri(allowed_scene_uri)
        canonical_raw = _canonical_file_uri(stripped)
        if not canonical_allowed or not canonical_raw:
            return False
        return canonical_raw == canonical_allowed
    return False


def _safe_close_popup(popup: Any) -> None:
    try:
        popup.close()
    except Exception:
        pass


def _safe_cancel_download(download: Any) -> None:
    try:
        download.cancel()
    except Exception:
        pass


def _create_sandboxed_context_and_page(
    browser: Any,
    scene_html_path: Path,
    *,
    viewport: Optional[Dict[str, int]] = None,
    device_scale_factor: Optional[float] = None,
) -> Tuple[Any, Any]:
    """Create a sandboxed Playwright context and page restricted to scene_html_path."""
    allowed_scene_uri = Path(scene_html_path).resolve().as_uri()
    context_kwargs: Dict[str, Any] = {
        "accept_downloads": False,
        "service_workers": "block",
    }
    if viewport is not None:
        context_kwargs["viewport"] = viewport
    if device_scale_factor is not None:
        context_kwargs["device_scale_factor"] = device_scale_factor

    context = browser.new_context(**context_kwargs)
    page = context.new_page()

    def _on_popup(popup: Any) -> None:
        if popup is not page:
            _safe_close_popup(popup)

    context.on("page", _on_popup)
    page.on("download", _safe_cancel_download)

    def handle_route(route: Any) -> None:
        if _is_allowed_scene_url(route.request.url, allowed_scene_uri):
            route.continue_()
        else:
            route.abort()

    page.route("**/*", handle_route)
    if hasattr(page, "route_web_socket"):
        page.route_web_socket("**/*", lambda ws: ws.close())

    return context, page


def check_scene_layout(
    html_content: str,
    duration_s: float,
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
    timeout_s: float = 30.0,
    expected_character_ids: Optional[List[str]] = None,
) -> List[str]:
    """Inspect a scene HTML animation in headless Chromium and return layout/motion violations.

    Checks at 10%, 50%, and 90% of ``duration_s``:
      1. Visible text: font-size >= 64px (transform-aware), <= 4 words total, inside x=65..960, y=270..1080.
      2. Main subject ([data-role="subject"]): at least one visible, strictly inside y=270..1080.
      3. Subtitle reserve zone (y=1080..1250): clear of all non-background painted elements.
      4. Squashed elements: no non-background element < 20% of its natural width or height
         (excluding entrance/exit where t <= 0.5s, t >= duration_s - 0.5s, or opacity < 0.85).
      5. Planned characters (when ``expected_character_ids`` provided): exists, visible, inside
         x=65..960, y=270..1080, natural aspect ratio preserved (distortion <= 15%), not occluded.
    And checks motion every 0.5s:
      6. No consecutive stretch > 1.0s with mean pixel difference < 0.5.
    """
    violations: List[str] = []
    if not isinstance(html_content, str) or not html_content.strip():
        return ["Render contract violated: HTML content is empty"]

    duration_s = max(0.1, float(duration_s))

    with tempfile.TemporaryDirectory() as tmp_dir:
        html_path = Path(tmp_dir) / "scene_check.html"
        html_path.write_text(html_content, encoding="utf-8")

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True, env=_minimal_chromium_env())
            watchdog_fired = False
            context = None

            def _on_watchdog_timeout():
                nonlocal watchdog_fired
                watchdog_fired = True
                try:
                    browser.close()
                except Exception:
                    pass

            watchdog_timer = threading.Timer(timeout_s, _on_watchdog_timeout)
            watchdog_timer.daemon = True
            watchdog_timer.start()

            try:
                context, page = _create_sandboxed_context_and_page(
                    browser,
                    html_path,
                    viewport={"width": width, "height": height},
                )

                page_errors: List[str] = []
                page.on("pageerror", lambda err: page_errors.append(str(err)))

                def on_console(msg):
                    if msg.type == "error":
                        text = msg.text
                        if "net::ERR_" in text or "Failed to load resource" in text:
                            return
                        page_errors.append(text)

                page.on("console", on_console)

                page.goto(html_path.resolve().as_uri(), wait_until="load", timeout=15000)

                has_render_frame = page.evaluate("typeof window.renderFrame === 'function'")
                if not has_render_frame:
                    return ["Render contract violated: window.renderFrame(t_seconds) is not defined"]

                if page_errors:
                    return [f"JavaScript errors during initial load: {'; '.join(page_errors)}"]

                def _seek(t_val: float) -> None:
                    if watchdog_fired:
                        raise TimeoutError(f"render timed out (exceeded {timeout_s}s limit)")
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
                        t_val,
                    )
                    if page_errors:
                        raise RuntimeError(f"JavaScript error at t={t_val:.2f}s: {'; '.join(page_errors)}")

                inspect_cfg = {
                    "safeXMin": SAFE_X_MIN,
                    "safeXMax": SAFE_X_MAX,
                    "safeYMin": SAFE_Y_MIN,
                    "safeYMax": SAFE_Y_MAX,
                    "subYMin": SUBTITLE_Y_MIN,
                    "subYMax": SUBTITLE_Y_MAX,
                    "minFont": MIN_FONT_SIZE_PX,
                    "maxWords": MAX_VISIBLE_WORDS,
                    "squashMin": SQUASH_RATIO_MIN,
                    "squashNat": SQUASH_MIN_NATURAL_PX,
                    "tol": _LAYOUT_FLOAT_TOL,
                    "viewW": width,
                    "viewH": height,
                    "expectedCharIds": list(expected_character_ids or []),
                    "charAspectMax": CHARACTER_ASPECT_DISTORTION_MAX,
                }

                # Sample layout at 10%, 50%, 90%
                samples_squash: List[Tuple[float, str, List[Dict[str, Any]]]] = []
                max_dims_by_idx: Dict[int, List[float]] = {}

                for frac, label in _LAYOUT_SAMPLE_FRACTIONS:
                    t_sample = round(duration_s * frac, 4)
                    _seek(t_sample)
                    res = page.evaluate(_LAYOUT_INSPECT_JS, inspect_cfg)

                    # 1. Text checks
                    total_words = int(res.get("totalWords", 0))
                    if total_words > MAX_VISIBLE_WORDS:
                        preview = str(res.get("textPreview", "")).strip()
                        if len(preview) > 60:
                            preview = preview[:57] + "..."
                        violations.append(
                            f't={label}: visible text has {total_words} words (max {MAX_VISIBLE_WORDS}): "{preview}"'
                        )
                    for issue in res.get("textIssues", []):
                        violations.append(f"t={label}: {issue['msg']}")

                    # 2. Main subject check
                    if int(res.get("visibleSubjectCount", 0)) == 0:
                        violations.append(f't={label}: missing visible [data-role="subject"] element')
                    for msg in res.get("subjectIssues", []):
                        violations.append(f"t={label}: {msg}")

                    # 3. Subtitle reserve zone check (cap per-timestamp messages to keep output readable)
                    sub_issues = res.get("subtitleIssues", [])
                    max_sub_report = 5
                    for msg in sub_issues[:max_sub_report]:
                        violations.append(f"t={label}: {msg}")
                    if len(sub_issues) > max_sub_report:
                        violations.append(
                            f"t={label}: ... and {len(sub_issues) - max_sub_report} more non-background element(s) in subtitle zone y={SUBTITLE_Y_MIN:.0f}..{SUBTITLE_Y_MAX:.0f}"
                        )

                    # 4. Planned multi-character checks
                    for msg in res.get("characterIssues", []):
                        violations.append(f"t={label}: {msg}")

                    # Collect squash metrics across samples for cross-sample baseline
                    entries = res.get("squashEntries", [])
                    samples_squash.append((t_sample, label, entries))
                    for entry in entries:
                        idx = int(entry["idx"])
                        mw = float(entry.get("measW", 0.0))
                        mh = float(entry.get("measH", 0.0))
                        if idx not in max_dims_by_idx:
                            max_dims_by_idx[idx] = [mw, mh]
                        else:
                            if mw > max_dims_by_idx[idx][0]:
                                max_dims_by_idx[idx][0] = mw
                            if mh > max_dims_by_idx[idx][1]:
                                max_dims_by_idx[idx][1] = mh

                # 4. Evaluate squashed elements (excluding entering/leaving edges & low opacity)
                for t_sample, label, entries in samples_squash:
                    if t_sample <= 0.5 or t_sample >= duration_s - 0.5:
                        continue
                    flagged_indices = set()
                    for entry in entries:
                        if float(entry.get("opacity", 1.0)) < 0.85:
                            continue
                        idx = int(entry["idx"])
                        if any(anc in flagged_indices for anc in entry.get("ancestors", [])):
                            continue

                        nat_w = float(entry.get("natW", 0.0))
                        nat_h = float(entry.get("natH", 0.0))
                        rel_sx = float(entry.get("relSx", 1.0))
                        rel_sy = float(entry.get("relSy", 1.0))
                        rect_w = float(entry.get("rectW", 0.0))
                        rect_h = float(entry.get("rectH", 0.0))
                        meas_w = float(entry.get("measW", 0.0))
                        meas_h = float(entry.get("measH", 0.0))
                        has_3d = bool(entry.get("has3d", False))
                        max_w, max_h = max_dims_by_idx.get(idx, (meas_w, meas_h))
                        elem_label = str(entry.get("label", "<element>"))

                        reason: Optional[str] = None
                        if nat_w >= SQUASH_MIN_NATURAL_PX and rel_sx < SQUASH_RATIO_MIN:
                            reason = f"width squashed to {rel_sx * 100:.1f}% of natural ({nat_w:.0f}px) (< 20%)"
                        elif nat_h >= SQUASH_MIN_NATURAL_PX and rel_sy < SQUASH_RATIO_MIN:
                            reason = f"height squashed to {rel_sy * 100:.1f}% of natural ({nat_h:.0f}px) (< 20%)"
                        elif has_3d and nat_w >= SQUASH_MIN_NATURAL_PX and (rect_w / nat_w) < SQUASH_RATIO_MIN:
                            reason = f"3D-projected width squashed to {(rect_w / nat_w) * 100:.1f}% ({rect_w:.0f}px of {nat_w:.0f}px) (< 20%)"
                        elif has_3d and nat_h >= SQUASH_MIN_NATURAL_PX and (rect_h / nat_h) < SQUASH_RATIO_MIN:
                            reason = f"3D-projected height squashed to {(rect_h / nat_h) * 100:.1f}% ({rect_h:.0f}px of {nat_h:.0f}px) (< 20%)"
                        elif max_w >= SQUASH_MIN_NATURAL_PX and (meas_w / max_w) < SQUASH_RATIO_MIN:
                            reason = f"width collapsed to {(meas_w / max_w) * 100:.1f}% ({meas_w:.0f}px of max {max_w:.0f}px) (< 20%)"
                        elif max_h >= SQUASH_MIN_NATURAL_PX and (meas_h / max_h) < SQUASH_RATIO_MIN:
                            reason = f"height collapsed to {(meas_h / max_h) * 100:.1f}% ({meas_h:.0f}px of max {max_h:.0f}px) (< 20%)"

                        if reason:
                            flagged_indices.add(idx)
                            violations.append(f"t={label}: element {elem_label} {reason}")

                # 5. Motion check every 0.5s
                motion_times: List[float] = []
                mt = 0.0
                while mt < duration_s - 1e-6:
                    motion_times.append(round(mt, 4))
                    mt += MOTION_STEP_S
                if not motion_times or abs(motion_times[-1] - duration_s) > 1e-4:
                    motion_times.append(round(duration_s, 4))

                if len(motion_times) >= 2:
                    prev_buf: Optional[bytes] = None
                    prev_t = motion_times[0]
                    static_stretch = 0.0
                    static_start = motion_times[0]

                    for t_cur in motion_times:
                        _seek(t_cur)
                        jpeg = page.screenshot(type="jpeg", quality=40)
                        cur_buf = _decode_grayscale_thumb(jpeg)
                        if prev_buf is not None:
                            diff = _mean_abs_diff_bytes(prev_buf, cur_buf)
                            dt = t_cur - prev_t
                            if diff < MOTION_DIFF_THRESHOLD:
                                if static_stretch == 0.0:
                                    static_start = prev_t
                                static_stretch += dt
                            else:
                                if static_stretch > MAX_STATIC_DURATION_S + 1e-6:
                                    violations.append(
                                        f"motion: static stretch from t={static_start:.1f}s to t={prev_t:.1f}s "
                                        f"({static_stretch:.1f}s > {MAX_STATIC_DURATION_S:.1f}s with mean pixel diff < {MOTION_DIFF_THRESHOLD})"
                                    )
                                static_stretch = 0.0
                        prev_buf = cur_buf
                        prev_t = t_cur

                    if static_stretch > MAX_STATIC_DURATION_S + 1e-6:
                        violations.append(
                            f"motion: static stretch from t={static_start:.1f}s to t={motion_times[-1]:.1f}s "
                            f"({static_stretch:.1f}s > {MAX_STATIC_DURATION_S:.1f}s with mean pixel diff < {MOTION_DIFF_THRESHOLD})"
                        )

            except Exception as exc:
                if watchdog_fired:
                    raise TimeoutError(f"render timed out (exceeded {timeout_s}s limit)") from exc
                raise
            finally:
                watchdog_timer.cancel()
                if context is not None:
                    try:
                        context.close()
                    except Exception:
                        pass
                try:
                    browser.close()
                except Exception:
                    pass

    return violations


def _extract_response_model(resp: Any) -> Optional[str]:
    """Safely extract non-empty model string from an LLM response object."""
    model = getattr(resp, "model", None)
    if isinstance(model, str) and model.strip():
        return model.strip()
    return None


def _is_render_contract_violation(violations: List[str]) -> bool:
    """Return True if layout check returned a renderFrame/initial-JS error instead of layout issues."""
    if len(violations) != 1:
        return False
    msg = violations[0].lower()
    return (
        "render contract violated" in msg
        or "javascript errors during initial load" in msg
    )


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
        self.last_scene_models: Dict[Any, str] = {}
        self.last_scene_layout: Dict[Any, Dict[str, Any]] = {}
        self._timings_lock = threading.Lock()
        self._user_id: str = "local"
        self.available_characters: List[SpecCharacterModel] = []
        self._run_dir: Optional[Path] = None

    def _extract_viewbox(self, svg_text: str) -> str:
        """Extract viewBox from SVG markup if available, otherwise return default."""
        match = re.search(r'viewBox=["\']([^"\']+)["\']', svg_text, re.IGNORECASE)
        if match:
            return match.group(1).strip()
        return "0 0 500 500"

    def _resolve_scene_characters(self, scene: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Resolve scene['characters'] against self.available_characters into unique tokens and image tags."""
        raw_scene_chars = scene.get("characters")
        if not isinstance(raw_scene_chars, list) or not raw_scene_chars:
            return []

        by_id: Dict[str, SpecCharacterModel] = {c.id: c for c in self.available_characters if c.id}
        resolved: List[Dict[str, Any]] = []
        used_tokens: set = set()
        seen_ids: set = set()

        for entry in raw_scene_chars:
            if not isinstance(entry, dict):
                continue
            cid = str(entry.get("id") or "").strip()
            if not cid or cid in seen_ids or cid not in by_id:
                continue
            seen_ids.add(cid)
            char_obj = by_id[cid]
            requested_label = entry.get("image_label")
            char_img = char_obj.get_image(requested_label)

            base_token = make_character_token(cid)
            token = base_token
            if token in used_tokens:
                suffix = 2
                inner = base_token[2:-2]
                while f"{{{{{inner}_{suffix}}}}}" in used_tokens:
                    suffix += 1
                token = f"{{{{{inner}_{suffix}}}}}"
            used_tokens.add(token)

            img_path = _resolve_local_image_path(char_img.path, self._run_dir) if char_img else None
            img_tag = ""
            if img_path is not None and char_img is not None:
                img_tag = build_character_img_tag(
                    char_id=char_obj.id,
                    char_name=char_obj.name,
                    img_path=img_path,
                    mime_type=char_img.mime_type,
                )

            resolved.append({
                "id": char_obj.id,
                "name": char_obj.name or char_obj.id,
                "description": char_obj.description or "",
                "image_label": char_img.label if char_img else "",
                "image_path": str(img_path) if img_path else "",
                "has_image": bool(img_tag),
                "token": token,
                "img_tag": img_tag,
            })

        return resolved

    def prepare(self, run_ctx: Dict[str, Any], character: CharacterModel) -> None:
        """Prepare design kit and (only when requested) character slot content once per run."""
        self._user_id = str(run_ctx.get("user_id") or "").strip() or "local"
        run_dir = Path(run_ctx["run_dir"])
        self._run_dir = run_dir
        self.agent_dir = Path(run_ctx.get("agent_dir") or (run_dir / "video_gen"))
        self.agent_dir.mkdir(parents=True, exist_ok=True)
        self.available_characters = _parse_spec_characters(run_ctx.get("characters"))

        kit_file = self.agent_dir / "design_kit.json"
        svg_file = self.agent_dir / "character.svg"

        want_legacy_character = has_requested_character(character)
        is_multi_character = bool(self.available_characters)
        if is_multi_character or not want_legacy_character:
            # Multi-character or no-character run: do NOT generate, write, or reuse character.svg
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
                user_id=self._user_id,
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
                user_id=self._user_id,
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
            user_id=self._user_id,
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
                user_id=self._user_id,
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

        call_user_id = str(target.get("user_id") or self._user_id or "local").strip() or "local"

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
            user_id=call_user_id,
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
        user_id: Optional[str] = None,
    ) -> str:
        """Invoke LLM for HTML animation code; replace/strip character tokens; test render; retry on error."""
        effective_user_id = str(user_id or self._user_id or "local").strip() or "local"
        scene_id = scene.get("id", 1)

        is_multi_char_run = bool(self.available_characters)
        planned_chars = self._resolve_scene_characters(scene) if is_multi_char_run else []
        planned_img_chars = [c for c in planned_chars if c["has_image"]]

        want_legacy_character = (not is_multi_char_run) and has_requested_character(character)
        token_map: Dict[str, str] = {}
        expected_char_ids: List[str] = []

        if is_multi_char_run:
            for c in planned_img_chars:
                token_map[c["token"]] = c["img_tag"]
                expected_char_ids.append(c["id"])
        elif want_legacy_character:
            token_map["{{CHARACTER}}"] = self.character_slot_content

        kit = _normalize_design_kit(self.design_kit or {})
        palette_str = json.dumps(kit.get("palette", {}))
        fonts_str = json.dumps(kit.get("fonts", {}))
        background_style = kit["background_style"]
        line_weight = kit["line_weight"]
        lighting = kit["lighting"]

        art_direction_block = (
            "ART DIRECTION & LAYOUT RULES (1080x1920 vertical 9:16):\n"
            "- One clear focal subject that shows what the narration says, readable in 1 second on a phone.\n"
            "- REQUIRED DOM ROLE ATTRIBUTES:\n"
            "  * Mark the main focal subject wrapper element with data-role=\"subject\" and keep it strictly inside y=270..1080 (and x=65..960).\n"
            "  * Mark ALL background/backdrop layers (gradients, grid lines, ambient glow behind everything) with data-role=\"background\".\n"
            "- Safe layout zones on 1080x1920:\n"
            "  * Main subject strictly between y=270 and y=1080.\n"
            "  * y=1080 to y=1250 reserved for subtitles: NOTHING except data-role=\"background\" elements may enter y=1080..1250.\n"
            "  * Below y=1250: background only.\n"
            "  * Keep 65 px clear on the left (x >= 65) and 120 px clear on the right (x <= 960).\n"
            "- On-screen text only if essential: <= 4 words total across the entire scene, font-size >= 64 px, inside x=65..960 and y=270..1080, never repeating the narration.\n"
            "- Avoid squashing any element below 20% of its natural width or height (e.g. use SVG path/rotation rather than scaleX(0) / scaleY(0) flattening for 3D globes!).\n"
            "- Continuous motion for the whole clip, with an entrance in the first 0.5 s. Never pause longer than 1.0 s.\n"
            "- Match the shared design kit background_style, line_weight, and lighting so all scenes look like one video.\n\n"
        )

        character_contract_block = ""
        if planned_img_chars:
            token_list_str = ", ".join(c["token"] for c in planned_img_chars)
            character_contract_block = (
                "CHARACTER CONSISTENCY SLOT CONTRACT (MULTI-CHARACTER):\n"
                "- NEVER draw or redraw any character as SVG or inline artwork.\n"
                f"- Place EACH required placeholder token ({token_list_str}) inside its own animated container wrapper "
                "(e.g. `<div class=\"char-wrap\" style=\"position:absolute; left:200px; top:380px; width:360px; height:520px; z-index:10;\">{{CHAR_ID}}</div>`).\n"
                "- Animate each wrapper container to enter, move, scale (uniformly), tilt, and react smoothly.\n"
                "- Keep each character's natural proportions (NEVER stretch or squash with non-uniform scaleX/scaleY).\n"
                "- NEVER cover or occlude any character with text, shapes, or overlays (keep character wrappers above props/cards).\n"
                "- Keep EVERY character strictly inside the safe area (x=65..960, y=270..1080).\n\n"
            )
        elif want_legacy_character:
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
        if planned_img_chars:
            user_lines.append("Characters assigned to this scene:")
            for c in planned_img_chars:
                desc_part = f" — {c['description']}" if c["description"] else ""
                pose_part = f" (pose: {c['image_label']})" if c["image_label"] else ""
                user_lines.append(f"  - {c['token']}: {c['name']} [id={c['id']}]{pose_part}{desc_part}")
            user_lines.append("")
            user_lines.append(
                "Write the complete self-contained HTML document. Remember: NEVER redraw the characters. "
                "Place each character token inside its own animated wrapper (enter, move, scale, tilt, react), "
                "uncovered, with natural proportions, strictly inside x=65..960 and y=270..1080."
            )
        elif want_legacy_character:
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
        winning_model: Optional[str] = None
        layout_meta: Optional[Dict[str, Any]] = None
        if planned_img_chars:
            tokens_joined = ", ".join(c["token"] for c in planned_img_chars)
            retry_slot_note = f"each required token ({tokens_joined}) is placed in its own wrapper, "
            repair_token_note = f"Keep each character token ({tokens_joined}) inside its own uncovered, undistorted wrapper in x=65..960, y=270..1080. "
        elif want_legacy_character:
            retry_slot_note = "the token {{CHARACTER}} is placed in your wrapper, "
            repair_token_note = "Keep the {{CHARACTER}} token inside its wrapper. "
        else:
            retry_slot_note = ""
            repair_token_note = ""

        def _call_llm(msgs: List[Dict[str, Any]]) -> Tuple[str, str, Optional[str]]:
            nonlocal llm_time_s
            t_start = time.perf_counter()
            response = complete(
                agent="video_gen",
                messages=msgs,
                json_schema=SCENE_HTML_SCHEMA,
                user_id=effective_user_id,
            )
            llm_time_s += time.perf_counter() - t_start
            data = response.data if isinstance(response.data, dict) else json.loads(response.text)
            raw = data.get("html", "")
            rendered = apply_character_tokens(raw, token_map)
            return raw, rendered, _extract_response_model(response)

        def _run_layout_check(html_text: str) -> List[str]:
            try:
                return check_scene_layout(
                    html_text,
                    duration_s,
                    width=width,
                    height=height,
                    timeout_s=self.render_timeout_s,
                    expected_character_ids=expected_char_ids or None,
                )
            except Exception as check_err:
                if "render timed out" in str(check_err).lower():
                    raise RuntimeError(f"Scene {scene_id} render timed out: {check_err}") from check_err
                raise

        try:
            # Attempt 0: initial generation
            raw_html, rendered_html, model_name = _call_llm(messages)
            winning_model = model_name
            with open(html_file, "w", encoding="utf-8") as f:
                f.write(rendered_html)

            # Validate renderFrame & run layout check
            violations = _run_layout_check(rendered_html)

            # If initial HTML fails renderFrame / initial JS load, do one render-contract retry
            if _is_render_contract_violation(violations):
                err_msg = violations[0]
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
                raw_html, rendered_html, model_name = _call_llm(retry_messages)
                winning_model = model_name
                with open(html_file, "w", encoding="utf-8") as f:
                    f.write(rendered_html)

                violations = _run_layout_check(rendered_html)
                if _is_render_contract_violation(violations):
                    raise RuntimeError(
                        f"Scene {scene_id} HTML animation failed rendering after retry: {violations[0]}"
                    )

            # Layout repair loop (up to MAX_LAYOUT_REPAIRS = 2 repair attempts; up to 3 candidates)
            violations_before = list(violations)
            candidates: List[Dict[str, Any]] = [
                {
                    "attempt_idx": 0,
                    "raw_html": raw_html,
                    "rendered_html": rendered_html,
                    "model": model_name,
                    "violations": list(violations),
                    "valid_render": True,
                }
            ]
            attempt_counts: List[int] = [len(violations)]
            repair_attempts = 0
            cur_raw_html = raw_html
            cur_violations = list(violations)

            while cur_violations and repair_attempts < MAX_LAYOUT_REPAIRS:
                repair_attempts += 1
                bullet_list = "\n".join(f"- {v}" for v in cur_violations)
                repair_messages = list(messages)
                repair_messages.append({"role": "assistant", "content": json.dumps({"html": cur_raw_html})})
                repair_messages.append({
                    "role": "user",
                    "content": (
                        "The generated scene HTML failed automated layout and motion checks with these exact violations:\n"
                        f"{bullet_list}\n\n"
                        "Please fix every violation above while preserving the scene intent, "
                        "window.renderFrame(t_seconds), data-role=\"subject\", data-role=\"background\", "
                        "safe zones (x=65..960, y=270..1080; subtitle zone y=1080..1250 background-only), "
                        "text rules (<= 4 words, >= 64px), no squashing below 20%, and continuous motion (no pause > 1.0s). "
                        f"{repair_token_note}"
                        "Return the corrected HTML in { 'html': '...' }."
                    ),
                })
                rep_raw, rep_rendered, rep_model = _call_llm(repair_messages)
                try:
                    rep_violations = _run_layout_check(rep_rendered)
                    rep_valid = not _is_render_contract_violation(rep_violations)
                except RuntimeError as rep_err:
                    if "render timed out" in str(rep_err).lower():
                        rep_violations = [str(rep_err)]
                        rep_valid = False
                    else:
                        rep_violations = [str(rep_err)]
                        rep_valid = False

                attempt_counts.append(len(rep_violations))
                candidates.append(
                    {
                        "attempt_idx": repair_attempts,
                        "raw_html": rep_raw,
                        "rendered_html": rep_rendered,
                        "model": rep_model,
                        "violations": list(rep_violations),
                        "valid_render": rep_valid,
                    }
                )
                cur_raw_html = rep_raw
                cur_violations = list(rep_violations)
                if rep_valid and len(rep_violations) == 0:
                    break

            valid_candidates = [c for c in candidates if c["valid_render"]]
            pool = valid_candidates if valid_candidates else candidates
            best = min(pool, key=lambda c: (len(c["violations"]), c["attempt_idx"]))

            raw_html = best["raw_html"]
            rendered_html = best["rendered_html"]
            winning_model = best["model"]
            layout_meta = {
                "violations_before": violations_before,
                "violations_after": list(best["violations"]),
                "repair_attempts": repair_attempts,
                "attempt_counts": attempt_counts,
                "kept_attempt": best["attempt_idx"],
            }

            with open(html_file, "w", encoding="utf-8") as f:
                f.write(rendered_html)

            # Attempt render of the kept best HTML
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
            except LLMQuotaExhaustedError:
                raise
            except Exception as first_err:
                render_time_s += time.perf_counter() - tr0
                err_msg = str(first_err)
                if "render timed out" in err_msg.lower():
                    raise RuntimeError(f"Scene {scene_id} render timed out: {err_msg}") from first_err

                # Feedback error and retry once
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

                raw_html2, rendered_html2, model_name2 = _call_llm(retry_messages)
                winning_model = model_name2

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
                if winning_model:
                    self.last_scene_models[scene_id] = winning_model
                if layout_meta is not None:
                    self.last_scene_layout[scene_id] = layout_meta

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
            browser = p.chromium.launch(headless=True, env=_minimal_chromium_env())
            ffmpeg_proc: Optional[subprocess.Popen] = None
            watchdog_fired = False
            context = None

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
                context, page = _create_sandboxed_context_and_page(
                    browser,
                    html_path,
                    viewport={"width": width, "height": height},
                )

                page_errors: List[str] = []
                page.on("pageerror", lambda err: page_errors.append(str(err)))

                def on_console(msg):
                    if msg.type == "error":
                        text = msg.text
                        if "net::ERR_" in text or "Failed to load resource" in text:
                            return
                        page_errors.append(text)

                page.on("console", on_console)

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
                if context is not None:
                    try:
                        context.close()
                    except Exception:
                        pass
                try:
                    browser.close()
                except Exception:
                    pass


# Register canonical engine
register_provider("ai_code", AICodeProvider)
