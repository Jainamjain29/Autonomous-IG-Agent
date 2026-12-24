"""Streamlit AI Settings dashboard for configuring agent models, API keys, and social accounts.

Run:  streamlit run dashboard/ai_settings.py
"""
from __future__ import annotations

import os
import sys
from typing import Any, Dict, List

# Ensure repo root is on sys.path for absolute imports
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import streamlit as st

from core.llm.provider_catalog import (
    LABEL_TO_PROVIDER,
    THINKING_LEVEL_OPTIONS,
    fetch_provider_models,
    get_provider_spec,
    normalize_storage_provider,
    resolve_provider_choice,
)
from core.settings.crypto import get_master_key
from core.settings.service import (
    delete_api_key,
    delete_social_account,
    get_api_key_status,
    get_effective_config,
    get_social_account_status,
    get_video_settings,
    last_calls,
    reset_agent_config,
    resolve_api_key,
    save_agent_config,
    save_video_settings,
    set_api_key,
    set_social_account,
    test_connection,
)
from core.settings.store import list_api_keys

st.set_page_config(page_title="AI Settings", page_icon="⚙️", layout="wide")

st.title("⚙️ AI Model & Gateway Settings")
st.caption("Manage LLM providers, models, credentials, social accounts, and usage across pipeline agents.")

current_user_id = str(st.session_state.get("user_id") or "local").strip() or "local"

# Check for master key
has_master_key = True
try:
    get_master_key()
except Exception:
    has_master_key = False
    st.warning(
        "⚠️ **SETTINGS_MASTER_KEY is not set.** "
        "Encrypted database key storage is disabled until initialized. "
        "Run `python -m core.settings.init_key` in your terminal to generate and add it to `.env`."
    )


def _clear_agent_widget_state(agent_name: str) -> None:
    """Drop cached per-agent widget state so saved/default values reload cleanly."""
    suffixes = (
        "prov_label",
        "prev_prov",
        "base_url",
        "key_env",
        "model",
        "models",
        "model_pick",
        "prev_model_pick",
        "thinking_level",
        "temp",
        "timeout",
        "max_tok",
    )
    for tier_prefix in ("p", "b"):
        for suffix in suffixes:
            st.session_state.pop(f"{agent_name}_{tier_prefix}_{suffix}", None)


def _render_tier_editor(
    ag: str,
    tier_prefix: str,
    label_prefix: str,
    tier_eff: Dict[str, Any],
    tier_sources: Dict[str, Any],
    user_id: str,
) -> Dict[str, Any]:
    """Render primary or backup tier settings and return a validated-ready config dict."""
    prov_src = tier_sources.get("provider", "default")
    initial_choice = resolve_provider_choice(
        tier_eff.get("provider", "gemini"),
        tier_eff.get("base_url"),
    )

    # Use label-to-value dict mapping (no format_func for Streamlit 1.32.0 AppTest compatibility)
    provider_label_map: Dict[str, str] = dict(LABEL_TO_PROVIDER)
    if initial_choice == "fake":
        provider_label_map["Fake (tests)"] = "fake"
    label_options: List[str] = list(provider_label_map.keys())
    value_to_label: Dict[str, str] = {v: k for k, v in provider_label_map.items()}
    default_label = value_to_label.get(initial_choice, "Gemini")

    prov_key = f"{ag}_{tier_prefix}_prov_label"
    prev_prov_key = f"{ag}_{tier_prefix}_prev_prov"
    base_url_key = f"{ag}_{tier_prefix}_base_url"
    key_env_key = f"{ag}_{tier_prefix}_key_env"
    model_key = f"{ag}_{tier_prefix}_model"
    models_cache_key = f"{ag}_{tier_prefix}_models"
    model_pick_key = f"{ag}_{tier_prefix}_model_pick"
    prev_model_pick_key = f"{ag}_{tier_prefix}_prev_model_pick"

    selected_label = st.selectbox(
        f"{label_prefix}Provider [{prov_src}]",
        options=label_options,
        index=label_options.index(default_label),
        key=prov_key,
    )
    selected_choice = provider_label_map[selected_label]
    selected_spec = get_provider_spec(selected_choice)

    # Seed initial values or auto-fill base_url and api_key_env when provider changes
    if prev_prov_key not in st.session_state:
        st.session_state[prev_prov_key] = selected_choice
        if base_url_key not in st.session_state:
            st.session_state[base_url_key] = (
                str(tier_eff.get("base_url") or "").strip()
                or (selected_spec.base_url if selected_spec else "")
            )
        if key_env_key not in st.session_state:
            st.session_state[key_env_key] = (
                str(tier_eff.get("api_key_env") or "").strip()
                or (selected_spec.key_env if selected_spec else "")
            )
    elif st.session_state[prev_prov_key] != selected_choice:
        st.session_state[prev_prov_key] = selected_choice
        st.session_state[base_url_key] = selected_spec.base_url if selected_spec else ""
        st.session_state[key_env_key] = selected_spec.key_env if selected_spec else ""
        st.session_state.pop(models_cache_key, None)
        st.session_state.pop(model_pick_key, None)
        st.session_state.pop(prev_model_pick_key, None)

    base_src = tier_sources.get("base_url", "default")
    base_url_val = st.text_input(
        f"{label_prefix}Base URL [{base_src}]",
        key=base_url_key,
        placeholder="https://your-endpoint.example.com/v1" if selected_choice == "custom" else "",
    )

    key_src = tier_sources.get("api_key_env", "default")
    key_env_val = st.text_input(
        f"{label_prefix}API Key Env Name [{key_src}]",
        key=key_env_key,
    )

    # Model discovery (on explicit button click only — never blocks render/tests with network calls)
    if model_key not in st.session_state:
        st.session_state[model_key] = str(tier_eff.get("model", "") or "")

    clean_key_env = key_env_val.strip()
    key_status = get_api_key_status(clean_key_env, user_id=user_id) if clean_key_env else {"status": "missing"}
    has_key_for_provider = key_status.get("status") in ("saved", "env")
    load_disabled = (not has_key_for_provider) or (selected_choice == "fake")

    if st.button(
        f"🔄 Load {label_prefix.strip().lower() or 'primary'} models",
        key=f"{ag}_{tier_prefix}_load_models",
        disabled=load_disabled,
    ):
        resolved_key = resolve_api_key(clean_key_env, user_id=user_id)
        if not resolved_key:
            st.error(f"API key `{clean_key_env}` is missing.")
        else:
            try:
                loaded_models = fetch_provider_models(
                    selected_choice,
                    resolved_key,
                    base_url=base_url_val.strip() or None,
                )
                st.session_state[models_cache_key] = loaded_models
                st.session_state.pop(model_pick_key, None)
                st.session_state.pop(prev_model_pick_key, None)
                if loaded_models:
                    st.success(f"Loaded {len(loaded_models)} model(s).")
                else:
                    st.info("No models returned. Enter a model name manually below.")
            except Exception as err:
                st.error(f"Could not load models: {err}")

    cached_models = st.session_state.get(models_cache_key) or []
    if cached_models:
        pick_options: Dict[str, str] = {"Enter manually": ""}
        for model_id in cached_models:
            pick_options[model_id] = model_id
        picked_label = st.selectbox(
            f"{label_prefix}Available Models",
            options=list(pick_options.keys()),
            index=0,
            key=model_pick_key,
        )
        picked_value = pick_options[picked_label]
        if st.session_state.get(prev_model_pick_key) != picked_value:
            st.session_state[prev_model_pick_key] = picked_value
            if picked_value:
                st.session_state[model_key] = picked_value

    # Manual model text entry is always available as fallback
    model_src = tier_sources.get("model", "default")
    model_val = st.text_input(
        f"{label_prefix}Model [{model_src}]",
        key=model_key,
    )

    # Thinking Level
    thinking_src = tier_sources.get("thinking_level", "default")
    thinking_labels = list(THINKING_LEVEL_OPTIONS.keys())
    thinking_val_to_label = {v: k for k, v in THINKING_LEVEL_OPTIONS.items()}
    current_thinking = str(tier_eff.get("thinking_level") or "").strip().lower()
    default_thinking_label = thinking_val_to_label.get(current_thinking, "Default / unset")
    selected_thinking_label = st.selectbox(
        f"{label_prefix}Thinking Level [{thinking_src}]",
        options=thinking_labels,
        index=thinking_labels.index(default_thinking_label),
        key=f"{ag}_{tier_prefix}_thinking_level",
    )
    selected_thinking = THINKING_LEVEL_OPTIONS[selected_thinking_label]

    # Temperature
    temp_src = tier_sources.get("temperature", "default")
    temp_val = st.slider(
        f"{label_prefix}Temperature [{temp_src}]",
        min_value=0.0,
        max_value=2.0,
        value=float(tier_eff.get("temperature", 0.7)),
        step=0.05,
        key=f"{ag}_{tier_prefix}_temp",
    )

    # Timeout
    timeout_src = tier_sources.get("timeout_s", "default")
    timeout_val = st.number_input(
        f"{label_prefix}Timeout Seconds [{timeout_src}]",
        min_value=1,
        max_value=600,
        value=int(tier_eff.get("timeout_s", 30)),
        key=f"{ag}_{tier_prefix}_timeout",
    )

    # Max Tokens
    tokens_src = tier_sources.get("max_tokens", "default")
    max_tokens_default = tier_eff.get("max_tokens") or 0
    max_tokens_val = st.number_input(
        f"{label_prefix}Max Tokens (0 = default) [{tokens_src}]",
        min_value=0,
        max_value=128000,
        value=int(max_tokens_default),
        key=f"{ag}_{tier_prefix}_max_tok",
    )

    storage_provider = normalize_storage_provider(selected_choice)
    cfg: Dict[str, Any] = {
        "provider": storage_provider,
        "model": model_val.strip(),
        "temperature": temp_val,
        "timeout_s": int(timeout_val),
        "api_key_env": clean_key_env,
    }
    if storage_provider == "openai_compat":
        cfg["base_url"] = base_url_val.strip()
    if max_tokens_val > 0:
        cfg["max_tokens"] = int(max_tokens_val)
    if selected_thinking:
        cfg["thinking_level"] = selected_thinking
    return cfg


# Top level navigation
tab_agents, tab_keys, tab_social = st.tabs(
    ["🤖 Agent Configurations", "🔑 API Keys", "📸 Social Accounts"]
)

KNOWN_KEYS = [
    "GEMINI_API_KEY",
    "OPENAI_API_KEY",
    "DEEPSEEK_API_KEY",
    "ANTHROPIC_API_KEY",
    "GROQ_API_KEY",
    "CUSTOM_API_KEY",
    "OPENROUTER_API_KEY",
]


with tab_keys:
    st.subheader("API Key Management")
    st.write(
        "Keys can be loaded from `.env` or saved encrypted in SQLite using Fernet encryption. "
        "Plaintext keys are never stored in the database or displayed in full."
    )

    # Gather all key names from known list + saved keys in DB
    all_key_names = set(KNOWN_KEYS)
    saved_key_records = list_api_keys(current_user_id)
    for r in saved_key_records:
        all_key_names.add(r["key_name"])

    st.markdown("---")
    for k_name in sorted(all_key_names):
        col1, col2, col3, col4 = st.columns([3, 3, 4, 2])
        status_info = get_api_key_status(k_name, current_user_id)
        status = status_info["status"]
        last4 = status_info["last4"]

        with col1:
            st.markdown(f"**`{k_name}`**")

        with col2:
            if status == "saved":
                st.success(f"🔒 Saved in DB (...{last4})")
            elif status == "env":
                st.info(f"📄 From .env (...{last4})")
            else:
                st.error("❌ Missing")

        with col3:
            new_val = st.text_input(
                f"Update {k_name}",
                type="password",
                key=f"input_{k_name}",
                placeholder="Paste key to set/override...",
                label_visibility="collapsed",
            )

        with col4:
            btn_col_a, btn_col_b = st.columns(2)
            with btn_col_a:
                if st.button("Save", key=f"save_{k_name}"):
                    if not has_master_key:
                        st.error("Cannot save: SETTINGS_MASTER_KEY missing.")
                    elif not new_val.strip():
                        st.error("Key value is empty.")
                    else:
                        set_api_key(k_name, new_val.strip(), current_user_id)
                        st.success("Saved!")
                        st.rerun()
            with btn_col_b:
                if status == "saved":
                    if st.button("Delete", key=f"del_{k_name}"):
                        delete_api_key(k_name, current_user_id)
                        st.success("Deleted from DB.")
                        st.rerun()

    st.markdown("---")
    st.markdown("#### Add Custom API Key")
    c_add1, c_add2, c_add3 = st.columns([3, 4, 2])
    with c_add1:
        custom_key_name = st.text_input("Key Name", placeholder="e.g. CUSTOM_API_KEY", key="custom_name")
    with c_add2:
        custom_key_val = st.text_input("Key Secret", type="password", placeholder="Secret value...", key="custom_val")
    with c_add3:
        st.write("")
        st.write("")
        if st.button("Add Key", key="btn_add_custom"):
            if not has_master_key:
                st.error("Cannot save: SETTINGS_MASTER_KEY missing.")
            elif not custom_key_name.strip() or not custom_key_val.strip():
                st.error("Provide both name and value.")
            else:
                set_api_key(custom_key_name.strip(), custom_key_val.strip(), current_user_id)
                st.success(f"Added {custom_key_name}!")
                st.rerun()


with tab_social:
    st.subheader("Social Accounts (Instagram)")
    st.write(
        "Connect your Instagram account credentials. Access tokens are encrypted with Fernet "
        "before saving and are never displayed in plaintext."
    )

    ig_status = get_social_account_status("instagram", user_id=current_user_id)
    ig_source = ig_status.get("source", "missing")
    ig_last4 = ig_status.get("last4")
    ig_expires = ig_status.get("expires_at")
    ig_account_id_existing = ig_status.get("account_id") or ""

    if ig_status.get("configured") and ig_source == "saved":
        exp_note = f" · expires: `{ig_expires}`" if ig_expires else ""
        st.success(
            f"🔒 Connected in DB — Account ID: `{ig_account_id_existing}` · "
            f"Token: `...{ig_last4}`{exp_note}"
        )
    elif ig_status.get("configured") and ig_source == "env":
        exp_note = f" · expires: `{ig_expires}`" if ig_expires else ""
        st.info(
            f"📄 Loaded from `.env` — Account ID: `{ig_account_id_existing}` · "
            f"Token: `...{ig_last4}`{exp_note}"
        )
    else:
        st.warning("❌ No Instagram account configured yet.")

    if "social_ig_account_id" not in st.session_state:
        st.session_state["social_ig_account_id"] = ig_account_id_existing
    if "social_ig_expires_at" not in st.session_state:
        st.session_state["social_ig_expires_at"] = ig_expires or ""

    ig_acct_input = st.text_input(
        "Instagram Account ID",
        key="social_ig_account_id",
        placeholder="e.g. 17841400000000000",
    )
    ig_token_input = st.text_input(
        "Instagram Access Token",
        type="password",
        key="social_ig_access_token",
        placeholder="Paste access token (stored encrypted)...",
    )
    ig_expires_input = st.text_input(
        "Token Expires At (optional)",
        key="social_ig_expires_at",
        placeholder="e.g. 2027-02-01T00:00:00Z",
    )

    soc_col1, soc_col2 = st.columns([2, 2])
    with soc_col1:
        if st.button("💾 Save Instagram Account", key="save_ig_social_btn"):
            if not has_master_key:
                st.error("Cannot save: SETTINGS_MASTER_KEY missing.")
            elif not ig_acct_input.strip() or not ig_token_input.strip():
                st.error("Provide both Instagram Account ID and Access Token.")
            else:
                try:
                    set_social_account(
                        "instagram",
                        ig_acct_input.strip(),
                        ig_token_input.strip(),
                        expires_at=ig_expires_input.strip() or None,
                        user_id=current_user_id,
                    )
                    st.session_state.pop("social_ig_access_token", None)
                    st.session_state.pop("social_ig_account_id", None)
                    st.session_state.pop("social_ig_expires_at", None)
                    st.success("Instagram account saved (token encrypted).")
                    st.rerun()
                except Exception as err:
                    st.error(f"Error saving Instagram account: {err}")
    with soc_col2:
        if st.button(
            "🗑️ Remove Instagram Account",
            key="delete_ig_social_btn",
            disabled=(ig_source != "saved"),
        ):
            delete_social_account("instagram", user_id=current_user_id)
            st.session_state.pop("social_ig_access_token", None)
            st.session_state.pop("social_ig_account_id", None)
            st.session_state.pop("social_ig_expires_at", None)
            st.success("Removed saved Instagram account.")
            st.rerun()


with tab_agents:
    st.subheader("Agent Model Tiers")
    st.write("Configure primary and backup models per pipeline agent. Overrides take precedence over `config/agents.yaml`.")

    agent_list = ["content", "video_gen", "sync_merge", "qc", "posting", "insight"]

    for ag in agent_list:
        with st.expander(f"🤖 **{ag.upper()} Agent**", expanded=False):
            eff = get_effective_config(ag, current_user_id)
            sources = eff.get("sources", {})
            backup_eff = eff.get("backup", {})
            backup_sources = sources.get("backup", {})

            col_p, col_b = st.columns(2)

            with col_p:
                st.markdown("### Primary Tier")
                primary_cfg = _render_tier_editor(
                    ag=ag,
                    tier_prefix="p",
                    label_prefix="",
                    tier_eff=eff,
                    tier_sources=sources,
                    user_id=current_user_id,
                )

            with col_b:
                st.markdown("### Backup Tier")
                backup_cfg = _render_tier_editor(
                    ag=ag,
                    tier_prefix="b",
                    label_prefix="Backup ",
                    tier_eff=backup_eff,
                    tier_sources=backup_sources,
                    user_id=current_user_id,
                )

            # Action buttons for Agent
            col_save, col_reset, col_test_p, col_test_b = st.columns(4)

            with col_save:
                if st.button("💾 Save Settings", key=f"save_btn_{ag}"):
                    new_cfg = dict(primary_cfg)
                    new_cfg["backup"] = backup_cfg
                    try:
                        save_agent_config(ag, current_user_id, new_cfg)
                        _clear_agent_widget_state(ag)
                        st.success(f"Saved configuration for {ag}!")
                        st.rerun()
                    except Exception as err:
                        st.error(f"Error saving: {err}")

            with col_reset:
                if st.button("🔄 Reset to Defaults", key=f"reset_btn_{ag}"):
                    reset_agent_config(ag, current_user_id)
                    _clear_agent_widget_state(ag)
                    st.success(f"Reset {ag} to defaults!")
                    st.rerun()

            with col_test_p:
                if st.button("🧪 Test Primary", key=f"test_p_{ag}"):
                    with st.spinner(f"Testing primary tier for {ag}..."):
                        res = test_connection(ag, tier="primary", user_id=current_user_id)
                        if res.get("ok"):
                            st.success(f"Primary OK ({res.get('latency_ms')}ms)")
                        else:
                            st.error(f"Primary Failed ({res.get('latency_ms')}ms)")
                        st.json(res)

            with col_test_b:
                if st.button("🧪 Test Backup", key=f"test_b_{ag}"):
                    with st.spinner(f"Testing backup tier for {ag}..."):
                        res = test_connection(ag, tier="backup", user_id=current_user_id)
                        if res.get("ok"):
                            st.success(f"Backup OK ({res.get('latency_ms')}ms)")
                        else:
                            st.error(f"Backup Failed ({res.get('latency_ms')}ms)")
                        st.json(res)

            if ag == "video_gen":
                st.markdown("---")
                st.markdown("### 🎬 Video Engine")
                vs = get_video_settings(current_user_id)
                vs_sources = vs.get("sources", {})
                engine_label_to_value = {
                    "AI-Coded Animation (ai_code)": "ai_code",
                    "Gemini Omni Video API (google_video)": "google_video",
                    "Placeholder (placeholder)": "placeholder",
                }
                engine_value_to_label = {v: k for k, v in engine_label_to_value.items()}
                engine_label_options = list(engine_label_to_value.keys())
                current_engine = vs.get("video_engine", "ai_code")
                default_engine_label = engine_value_to_label.get(current_engine, engine_label_options[0])

                resolution_options = ["360p", "720p", "1080p", "4k"]
                current_res = vs.get("google_video_resolution", "720p")
                res_idx = resolution_options.index(current_res) if current_res in resolution_options else 1

                ve_col1, ve_col2 = st.columns(2)
                with ve_col1:
                    selected_engine_label = st.selectbox(
                        f"Video Engine [{vs_sources.get('video_engine', 'default')}]",
                        options=engine_label_options,
                        index=engine_label_options.index(default_engine_label),
                        key="video_gen_engine",
                    )
                    selected_engine = engine_label_to_value[selected_engine_label]
                    google_video_model_input = st.text_input(
                        f"Google Video Model [{vs_sources.get('google_video_model', 'default')}]",
                        value=vs.get("google_video_model", "gemini-omni-1.2-flash"),
                        placeholder="e.g. gemini-omni-1.2-flash",
                        key="video_gen_google_video_model",
                    )
                    google_video_resolution_input = st.selectbox(
                        f"Google Video Resolution [{vs_sources.get('google_video_resolution', 'default')}]",
                        options=resolution_options,
                        index=res_idx,
                        key="video_gen_google_video_resolution",
                    )
                with ve_col2:
                    google_video_max_clips_input = st.number_input(
                        f"Google Video Max Clips per Run [{vs_sources.get('google_video_max_clips', 'default')}]",
                        min_value=1,
                        step=1,
                        value=int(vs.get("google_video_max_clips", 8)),
                        key="video_gen_google_video_max_clips",
                    )
                    google_video_cost_cap_input = st.number_input(
                        f"Google Video Cost Cap USD per Run [{vs_sources.get('google_video_cost_cap_usd', 'default')}]",
                        min_value=0.0,
                        step=0.25,
                        value=float(vs.get("google_video_cost_cap_usd", 5.0)),
                        key="video_gen_google_video_cost_cap_usd",
                    )
                    google_video_cost_per_sec_input = st.number_input(
                        f"Google Video Cost per Second USD (720p) [{vs_sources.get('google_video_cost_per_second_usd', 'default')}]",
                        min_value=0.0,
                        step=0.01,
                        value=float(vs.get("google_video_cost_per_second_usd", 0.07)),
                        key="video_gen_google_video_cost_per_second_usd",
                    )

                if st.button("💾 Save Video Engine Settings", key="save_video_engine_btn"):
                    try:
                        save_video_settings(
                            {
                                "video_engine": selected_engine,
                                "google_video_model": google_video_model_input.strip(),
                                "google_video_resolution": google_video_resolution_input,
                                "google_video_cost_per_second_usd": float(google_video_cost_per_sec_input),
                                "google_video_max_clips": int(google_video_max_clips_input),
                                "google_video_cost_cap_usd": float(google_video_cost_cap_input),
                            },
                            user_id=current_user_id,
                        )
                        st.success("Saved Video Engine settings!")
                        st.rerun()
                    except Exception as err:
                        st.error(f"Error saving video engine settings: {err}")

            # Last AI calls table
            st.markdown("#### Recent AI Calls")
            recent = last_calls(ag, user_id=current_user_id, limit=10)
            if recent:
                st.dataframe(recent, use_container_width=True)
            else:
                st.caption("No recent calls recorded for this agent.")
