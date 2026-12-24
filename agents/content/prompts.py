"""Prompt templates for the Content Agent."""
from __future__ import annotations

from typing import Any, List, Optional, Sequence
from agents.content.settings import (
    BRAND_HANDLE,
    BRAND_NAME,
    DEFAULT_BRAND_VOICE,
    DEFAULT_LANGUAGE,
    IG_MAX_HASHTAGS,
    SCENE_COUNT_MAX,
    SCENE_COUNT_MIN,
    SCENE_DURATION_MAX_S,
    SCENE_DURATION_MIN_S,
    TARGET_LENGTH_MAX_S,
    TARGET_LENGTH_MIN_S,
)

PROMPT_VERSION: str = "1.2.0"


def build_characters_block(characters: Optional[Sequence[Any]]) -> str:
    """Format available characters and their image labels for LLM scene assignment."""
    if not characters:
        return ""
    lines = [
        "\n\nAvailable Characters (assign per scene ONLY where the story actually needs them):",
    ]
    for char in characters:
        if isinstance(char, dict):
            cid = str(char.get("id") or "").strip()
            name = str(char.get("name") or cid).strip()
            desc = str(char.get("description") or "").strip()
            raw_imgs = char.get("images") or []
            labels = [
                str(img.get("label") if isinstance(img, dict) else getattr(img, "label", "")).strip()
                for img in raw_imgs
            ]
        else:
            cid = str(getattr(char, "id", "") or "").strip()
            name = str(getattr(char, "name", "") or cid).strip()
            desc = str(getattr(char, "description", "") or "").strip()
            labels = [
                str(getattr(img, "label", "")).strip()
                for img in (getattr(char, "images", None) or [])
            ]
        labels = [lbl for lbl in labels if lbl]
        labels_str = ", ".join(labels) if labels else "(none)"
        desc_part = f" — {desc}" if desc else ""
        lines.append(f"- id: \"{cid}\", name: \"{name}\"{desc_part} | image_labels: [{labels_str}]")

    lines.append(
        "\nCharacter Assignment Rules:\n"
        "- Add `characters: [{\"id\": \"<char_id>\", \"image_label\": \"<label>\"}]` to each scene "
        "ONLY when the story actually needs that character on screen.\n"
        "- Do NOT put a character in every scene unless the story needs it. Use `characters: []` for scenes without characters.\n"
        "- Use ONLY the exact `id` and `image_label` values listed above.\n"
        "- Maximum 3 characters per scene."
    )
    return "\n".join(lines)


def build_system_prompt(brand_voice: str = DEFAULT_BRAND_VOICE, language: str = DEFAULT_LANGUAGE) -> str:
    """Build the core system prompt establishing identity, brand voice, and output constraints."""
    return (
        f"You are the Content Agent for {BRAND_NAME} ({BRAND_HANDLE}). Version: {PROMPT_VERSION}.\n"
        f"Language: {language}.\n"
        f"Brand Voice: {brand_voice}\n\n"
        f"Your task is to produce structured content plans for short-form vertical video.\n"
        f"General Requirements:\n"
        f"- Target video length: between {int(TARGET_LENGTH_MIN_S)}s and {int(TARGET_LENGTH_MAX_S)}s (for generate/character modes).\n"
        f"- Scene count: {SCENE_COUNT_MIN} to {SCENE_COUNT_MAX} scenes.\n"
        f"- Narration style: Narration must be natural and spoken, with no filler (direct, conversational sentences people actually say aloud).\n"
        f"- Narration length per scene: Keep each scene concise (maximum ~18 words per scene, approximately 3–7 seconds of speech).\n"
        f"- Scene duration_hint_s: {int(SCENE_DURATION_MIN_S)}s to {int(SCENE_DURATION_MAX_S)}s per scene.\n"
        f"- Scene IDs must start at 1 and increment by 1 (1, 2, 3...).\n"
        f"- Hook must match the first spoken line of narration (scene 1 narration).\n"
        f"- Caption hook (hard requirement): The first line of the Instagram caption (and `caption`) must be a hook of at most 125 characters.\n"
        f"- Output up to {IG_MAX_HASHTAGS} relevant hashtags.\n"
        f"- Do NOT include hashtags directly inside the caption text (code will place them).\n"
        f"- Do NOT use '<' or '>' characters in YouTube title or description.\n"
        f"- AI Video Visual Prompt Rules: Visual prompts MUST be tailored for AI video generation: "
        f"no readable on-screen text, letters, logos, or brand marks; no split screens or side-by-side layouts; "
        f"one clear subject, centered, vertical 9:16 composition.\n"
        f"- Respond strictly in valid JSON adhering to the provided JSON schema."
    )


def build_generate_prompt(topic: str, characters: Optional[Sequence[Any]] = None) -> str:
    """Prompt for generating a complete concept from a topic."""
    char_block = build_characters_block(characters)
    return (
        f"Create a short-form vertical video plan for the topic: '{topic}'.\n\n"
        f"1. Hook: Write a compelling first spoken sentence that grabs attention immediately.\n"
        f"2. Script: Full narration text consisting of all scenes joined together.\n"
        f"3. Scenes: 4 to 8 sequential scenes. Each scene has id (integer starting at 1), "
        f"narration (natural and spoken with no filler, direct conversational sentences, maximum ~18 words per scene), visual_prompt (descriptive prompt for AI video generation: "
        f"one clear centered subject, vertical composition, no readable on-screen text, logos, or split screens), "
        f"and duration_hint_s (3.0 to 8.0, summing to 30-60s).\n"
        f"4. Caption: Engaging description for social media without hashtags. First line must be a hook of at most 125 characters (hard requirement).\n"
        f"5. Hashtags: Up to 5 relevant hashtags.\n"
        f"6. Platform Text: Instagram caption (first line must be a hook of at most 125 characters), YouTube title (<= 100 chars, no < or >) and description (<= 5000 chars, no < or >)."
        f"{char_block}"
    )


def build_script_prompt(
    script: str,
    topic: Optional[str] = None,
    characters: Optional[Sequence[Any]] = None,
) -> str:
    """Prompt for splitting a user-provided script into scenes without changing words."""
    topic_str = f"Topic: {topic}\n" if topic else ""
    char_block = build_characters_block(characters)
    return (
        f"{topic_str}"
        f"The user has provided an exact voiceover script below.\n"
        f"CRITICAL REQUIREMENT: The narration across all scenes must match this script WORD FOR WORD. "
        f"Do NOT add, remove, rewrite, paraphrase, or change ANY word or punctuation. "
        f"Only divide the exact script text across 4 to 8 sequential scenes.\n\n"
        f"User Script:\n\"\"\"{script}\"\"\"\n\n"
        f"Tasks:\n"
        f"1. Divide the script across 4 to 8 scenes (aim for max ~18 words per scene, duration_hint_s 3.0 to 8.0 each).\n"
        f"2. Hook must be the first spoken line (scene 1 narration).\n"
        f"3. Write rich, descriptive visual_prompt for each scene (one clear centered subject, vertical 9:16 composition, "
        f"no readable on-screen text, logos, or split screens).\n"
        f"4. Write title, caption (first line must be a hook of at most 125 characters), hashtags (up to 5), and platform_text (Instagram caption first line <= 125 characters, and YouTube)."
        f"{char_block}"
    )


def build_character_prompt(
    topic: str,
    character_desc: str = "",
    characters: Optional[Sequence[Any]] = None,
) -> str:
    """Prompt for concept generation with a consistent character or multi-character cast."""
    if characters:
        char_block = build_characters_block(characters)
        return (
            f"Topic: '{topic}'\n"
            f"{char_block.lstrip()}\n\n"
            f"Visual Prompt Rules: One clear centered subject, vertical 9:16 composition, no readable on-screen text, "
            f"letters, logos, or split screens.\n"
            f"Narration Rules: Narration must be natural and spoken, with no filler (direct, conversational sentences people actually say aloud). Maximum ~18 words per scene.\n"
            f"Caption Rule (hard requirement): The first line of `caption` and the Instagram caption must be a hook of at most 125 characters.\n\n"
            f"Generate the full video plan with 4 to 8 scenes, matching hook, durations 3.0 to 8.0s each (summing 30-60s), "
            f"caption, hashtags, and platform text."
        )
    return (
        f"Topic: '{topic}'\n"
        f"Character Specification: '{character_desc}'\n\n"
        f"CRITICAL REQUIREMENT: The character description ('{character_desc}') MUST appear in the "
        f"visual_prompt of EVERY single scene so that the character remains visually consistent throughout the video.\n\n"
        f"Visual Prompt Rules: One clear centered subject, vertical 9:16 composition, no readable on-screen text, "
        f"letters, logos, or split screens.\n"
        f"Narration Rules: Narration must be natural and spoken, with no filler (direct, conversational sentences people actually say aloud). Maximum ~18 words per scene.\n"
        f"Caption Rule (hard requirement): The first line of `caption` and the Instagram caption must be a hook of at most 125 characters.\n\n"
        f"Generate the full video plan with 4 to 8 scenes, matching hook, durations 3.0 to 8.0s each (summing 30-60s), "
        f"caption, hashtags, and platform text."
    )


def build_video_mode_prompt(topic: Optional[str] = None, description: Optional[str] = None) -> str:
    """Prompt for existing video mode (metadata/caption only)."""
    context = topic or description or "Short-form video"
    return (
        f"An existing video file has already been produced for: '{context}'.\n"
        f"CRITICAL RULE: Use ONLY facts, features, and details explicitly mentioned in the topic/description above. "
        f"Never invent features, numbers, version details, or claims. If the description is brief or thin, write a "
        f"general, engaging caption that invites people to watch the video.\n\n"
        f"Requirements:\n"
        f"- scenes MUST be an empty array []\n"
        f"- script MUST be an empty string \"\"\n"
        f"- Provide a catchy title, hook, engaging caption based strictly on given facts (first line must be a hook of at most 125 characters), up to 5 hashtags, and platform_text for Instagram (first line <= 125 characters) and YouTube.\n"
        f"- YouTube title <= 100 chars, description <= 5000 chars, no '<' or '>' characters."
    )


def build_repair_prompt(
    errors: List[str],
    raw_text: str,
    characters: Optional[Sequence[Any]] = None,
) -> str:
    """Prompt for repairing validation errors."""
    error_list = "\n".join(f"- {err}" for err in errors)
    char_block = build_characters_block(characters)
    return (
        f"Your previous output failed validation with the following errors:\n"
        f"{error_list}\n\n"
        f"Please fix all the errors listed above and return a completely valid JSON plan.\n"
        f"Remember: the first line of caption and Instagram caption must be a hook of at most 125 characters, "
        f"narration must be natural and spoken with no filler (max ~18 words per scene, under 8s speech), "
        f"and no readable text or split screens in visual prompts."
        f"{char_block}\n"
        f"Previous output was:\n{raw_text}"
    )


def build_script_retry_prompt(script: str, mismatch_detail: str) -> str:
    """Prompt for retrying script splitting when joined narration was not verbatim."""
    return (
        f"CRITICAL ERROR: Your previous response changed or dropped words from the original script.\n"
        f"Mismatch detail: {mismatch_detail}\n\n"
        f"The joined narration across all scenes must equal the user's script WORD FOR WORD when normalized.\n"
        f"Original Script:\n\"\"\"{script}\"\"\"\n\n"
        f"Please fix this immediately. Keep every single word identical to the original script."
    )
