"""Streamlit AI Settings dashboard for configuring agent models and API keys.

Run:  streamlit run dashboard/ai_settings.py
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any, Dict

# Ensure repo root is on sys.path for absolute imports
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import streamlit as st

from core.settings.crypto import get_master_key
from core.settings.service import (
    OPENAI_COMPAT_PRESETS,
    VALID_AGENTS,
    delete_api_key,
    get_api_key_status,
    get_effective_config,
    get_video_settings,
    last_calls,
    reset_agent_config,
    save_agent_config,
    save_video_settings,
    set_api_key,
    test_connection,
)
from core.settings.store import list_api_keys

st.set_page_config(page_title="AI Settings", page_icon="⚙️", layout="wide")

st.title("⚙️ AI Model & Gateway Settings")
st.caption("Manage LLM providers, models, credentials, and monitor usage across pipeline agents.")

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

# Sidebar / Top level navigation
tab_agents, tab_keys = st.tabs(["🤖 Agent Configurations", "🔑 API Keys"])

KNOWN_KEYS = [
    "GEMINI_API_KEY",
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
    "DEEPSEEK_API_KEY",
    "GROQ_API_KEY",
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
    saved_key_records = list_api_keys("local")
    for r in saved_key_records:
        all_key_names.add(r["key_name"])

    st.markdown("---")
    for k_name in sorted(all_key_names):
        col1, col2, col3, col4 = st.columns([3, 3, 4, 2])
        status_info = get_api_key_status(k_name, "local")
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
                        set_api_key(k_name, new_val.strip(), "local")
                        st.success("Saved!")
                        st.rerun()
            with btn_col_b:
                if status == "saved":
                    if st.button("Delete", key=f"del_{k_name}"):
                        delete_api_key(k_name, "local")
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
                set_api_key(custom_key_name.strip(), custom_key_val.strip(), "local")
                st.success(f"Added {custom_key_name}!")
                st.rerun()


with tab_agents:
    st.subheader("Agent Model Tiers")
    st.write("Configure primary and backup models per pipeline agent. Overrides take precedence over `config/agents.yaml`.")

    agent_list = ["content", "video_gen", "sync_merge", "qc", "posting", "insight"]

    for ag in agent_list:
        with st.expander(f"🤖 **{ag.upper()} Agent**", expanded=False):
            eff = get_effective_config(ag, "local")
            sources = eff.get("sources", {})
            backup_eff = eff.get("backup", {})
            backup_sources = sources.get("backup", {})

            col_p, col_b = st.columns(2)

            with col_p:
                st.markdown("### Primary Tier")
                # Provider
                p_prov_src = sources.get("provider", "default")
                p_provider = st.selectbox(
                    f"Provider [{p_prov_src}]",
                    options=["gemini", "openai_compat"],
                    index=0 if eff.get("provider", "gemini") == "gemini" else 1,
                    key=f"{ag}_p_prov",
                )

                # Base URL for openai_compat
                p_base_url = eff.get("base_url", "")
                p_base_src = sources.get("base_url", "default")
                if p_provider == "openai_compat":
                    preset_opts = ["Custom"] + list(OPENAI_COMPAT_PRESETS.keys())
                    current_preset = "Custom"
                    for p_name, p_url in OPENAI_COMPAT_PRESETS.items():
                        if p_url.rstrip("/") == p_base_url.rstrip("/"):
                            current_preset = p_name
                            break
                    preset_choice = st.selectbox(
                        f"Base URL Preset [{p_base_src}]",
                        options=preset_opts,
                        index=preset_opts.index(current_preset),
                        key=f"{ag}_p_preset",
                    )
                    if preset_choice != "Custom":
                        p_base_url = OPENAI_COMPAT_PRESETS[preset_choice]

                    p_base_url = st.text_input(
                        f"Base URL [{p_base_src}]",
                        value=p_base_url,
                        key=f"{ag}_p_base_url",
                    )

                # Model
                p_model_src = sources.get("model", "default")
                p_model = st.text_input(
                    f"Model [{p_model_src}]",
                    value=eff.get("model", ""),
                    key=f"{ag}_p_model",
                )

                # API Key Env Name
                p_key_src = sources.get("api_key_env", "default")
                p_key_env = st.text_input(
                    f"API Key Env Name [{p_key_src}]",
                    value=eff.get("api_key_env", "GEMINI_API_KEY" if p_provider == "gemini" else "OPENAI_API_KEY"),
                    key=f"{ag}_p_key_env",
                )

                # Temperature
                p_temp_src = sources.get("temperature", "default")
                p_temp = st.slider(
                    f"Temperature [{p_temp_src}]",
                    min_value=0.0,
                    max_value=2.0,
                    value=float(eff.get("temperature", 0.7)),
                    step=0.05,
                    key=f"{ag}_p_temp",
                )

                # Timeout
                p_timeout_src = sources.get("timeout_s", "default")
                p_timeout = st.number_input(
                    f"Timeout Seconds [{p_timeout_src}]",
                    min_value=1,
                    max_value=600,
                    value=int(eff.get("timeout_s", 30)),
                    key=f"{ag}_p_timeout",
                )

                # Max Tokens
                p_tokens_src = sources.get("max_tokens", "default")
                p_max_tokens_val = eff.get("max_tokens") or 0
                p_max_tokens = st.number_input(
                    f"Max Tokens (0 = default) [{p_tokens_src}]",
                    min_value=0,
                    max_value=128000,
                    value=int(p_max_tokens_val),
                    key=f"{ag}_p_max_tok",
                )

            with col_b:
                st.markdown("### Backup Tier")
                b_prov_src = backup_sources.get("provider", "default")
                b_provider = st.selectbox(
                    f"Backup Provider [{b_prov_src}]",
                    options=["gemini", "openai_compat"],
                    index=0 if backup_eff.get("provider", "gemini") == "gemini" else 1,
                    key=f"{ag}_b_prov",
                )

                b_base_url = backup_eff.get("base_url", "")
                b_base_src = backup_sources.get("base_url", "default")
                if b_provider == "openai_compat":
                    b_preset_opts = ["Custom"] + list(OPENAI_COMPAT_PRESETS.keys())
                    b_current_preset = "Custom"
                    for p_name, p_url in OPENAI_COMPAT_PRESETS.items():
                        if p_url.rstrip("/") == b_base_url.rstrip("/"):
                            b_current_preset = p_name
                            break
                    b_preset_choice = st.selectbox(
                        f"Backup Base URL Preset [{b_base_src}]",
                        options=b_preset_opts,
                        index=b_preset_opts.index(b_current_preset),
                        key=f"{ag}_b_preset",
                    )
                    if b_preset_choice != "Custom":
                        b_base_url = OPENAI_COMPAT_PRESETS[b_preset_choice]

                    b_base_url = st.text_input(
                        f"Backup Base URL [{b_base_src}]",
                        value=b_base_url,
                        key=f"{ag}_b_base_url",
                    )

                b_model_src = backup_sources.get("model", "default")
                b_model = st.text_input(
                    f"Backup Model [{b_model_src}]",
                    value=backup_eff.get("model", ""),
                    key=f"{ag}_b_model",
                )

                b_key_src = backup_sources.get("api_key_env", "default")
                b_key_env = st.text_input(
                    f"Backup API Key Env Name [{b_key_src}]",
                    value=backup_eff.get("api_key_env", "GEMINI_API_KEY" if b_provider == "gemini" else "OPENAI_API_KEY"),
                    key=f"{ag}_b_key_env",
                )

                b_temp_src = backup_sources.get("temperature", "default")
                b_temp = st.slider(
                    f"Backup Temperature [{b_temp_src}]",
                    min_value=0.0,
                    max_value=2.0,
                    value=float(backup_eff.get("temperature", 0.7)),
                    step=0.05,
                    key=f"{ag}_b_temp",
                )

                b_timeout_src = backup_sources.get("timeout_s", "default")
                b_timeout = st.number_input(
                    f"Backup Timeout Seconds [{b_timeout_src}]",
                    min_value=1,
                    max_value=600,
                    value=int(backup_eff.get("timeout_s", 30)),
                    key=f"{ag}_b_timeout",
                )

                b_tokens_src = backup_sources.get("max_tokens", "default")
                b_max_tokens_val = backup_eff.get("max_tokens") or 0
                b_max_tokens = st.number_input(
                    f"Backup Max Tokens (0 = default) [{b_tokens_src}]",
                    min_value=0,
                    max_value=128000,
                    value=int(b_max_tokens_val),
                    key=f"{ag}_b_max_tok",
                )

            # Action buttons for Agent
            col_save, col_reset, col_test_p, col_test_b = st.columns(4)

            with col_save:
                if st.button("💾 Save Settings", key=f"save_btn_{ag}"):
                    new_cfg: Dict[str, Any] = {
                        "provider": p_provider,
                        "model": p_model.strip(),
                        "temperature": p_temp,
                        "timeout_s": int(p_timeout),
                        "api_key_env": p_key_env.strip(),
                    }
                    if p_provider == "openai_compat":
                        new_cfg["base_url"] = p_base_url.strip()
                    if p_max_tokens > 0:
                        new_cfg["max_tokens"] = int(p_max_tokens)

                    backup_cfg: Dict[str, Any] = {
                        "provider": b_provider,
                        "model": b_model.strip(),
                        "temperature": b_temp,
                        "timeout_s": int(b_timeout),
                        "api_key_env": b_key_env.strip(),
                    }
                    if b_provider == "openai_compat":
                        backup_cfg["base_url"] = b_base_url.strip()
                    if b_max_tokens > 0:
                        backup_cfg["max_tokens"] = int(b_max_tokens)

                    new_cfg["backup"] = backup_cfg

                    try:
                        save_agent_config(ag, "local", new_cfg)
                        st.success(f"Saved configuration for {ag}!")
                        st.rerun()
                    except Exception as err:
                        st.error(f"Error saving: {err}")

            with col_reset:
                if st.button("🔄 Reset to Defaults", key=f"reset_btn_{ag}"):
                    reset_agent_config(ag, "local")
                    st.success(f"Reset {ag} to defaults!")
                    st.rerun()

            with col_test_p:
                if st.button("🧪 Test Primary", key=f"test_p_{ag}"):
                    with st.spinner(f"Testing primary tier for {ag}..."):
                        res = test_connection(ag, tier="primary", user_id="local")
                        if res.get("ok"):
                            st.success(f"Primary OK ({res.get('latency_ms')}ms)")
                        else:
                            st.error(f"Primary Failed ({res.get('latency_ms')}ms)")
                        st.json(res)

            with col_test_b:
                if st.button("🧪 Test Backup", key=f"test_b_{ag}"):
                    with st.spinner(f"Testing backup tier for {ag}..."):
                        res = test_connection(ag, tier="backup", user_id="local")
                        if res.get("ok"):
                            st.success(f"Backup OK ({res.get('latency_ms')}ms)")
                        else:
                            st.error(f"Backup Failed ({res.get('latency_ms')}ms)")
                        st.json(res)

            if ag == "video_gen":
                st.markdown("---")
                st.markdown("### 🎬 Video Engine")
                vs = get_video_settings("local")
                vs_sources = vs.get("sources", {})
                engine_options = ["ai_code", "google_video", "placeholder"]
                engine_labels = {
                    "ai_code": "AI-Coded Animation (ai_code)",
                    "google_video": "Gemini Omni Video API (google_video)",
                    "placeholder": "Placeholder (placeholder)",
                }
                current_engine = vs.get("video_engine", "ai_code")
                engine_idx = engine_options.index(current_engine) if current_engine in engine_options else 0

                resolution_options = ["360p", "720p", "1080p", "4k"]
                current_res = vs.get("google_video_resolution", "720p")
                res_idx = resolution_options.index(current_res) if current_res in resolution_options else 1

                ve_col1, ve_col2 = st.columns(2)
                with ve_col1:
                    selected_engine = st.selectbox(
                        f"Video Engine [{vs_sources.get('video_engine', 'default')}]",
                        options=engine_options,
                        index=engine_idx,
                        format_func=lambda opt: engine_labels.get(opt, opt),
                        key="video_gen_engine",
                    )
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
                            user_id="local",
                        )
                        st.success("Saved Video Engine settings!")
                        st.rerun()
                    except Exception as err:
                        st.error(f"Error saving video engine settings: {err}")

            # Last AI calls table
            st.markdown("#### Recent AI Calls")
            recent = last_calls(ag, user_id="local", limit=10)
            if recent:
                st.dataframe(recent, use_container_width=True)
            else:
                st.caption("No recent calls recorded for this agent.")
