"""Settings for the voltage/flow MB protocol, saved in the campaign adapter config."""
from pathlib import Path

import streamlit as st


def _save_current_limit(key):
    config = dict(st.session_state.get("process_adapter_config", {}) or {})
    config["bkk_current_limit_a"] = float(st.session_state[key])
    st.session_state.process_adapter_config = config


def render_protocol_settings(prefix):
    script = st.session_state.get("running_protocol_script")
    if script and Path(str(script)).stem == "MB_current_density_flow":
        _render_current_flow_settings(prefix)
        return
    if not script or Path(str(script)).stem != "MB_voltage_flow":
        return
    from running_protocols.MB_voltage_flow import BKK_DEFAULT_CURRENT_LIMIT_A, BKK_MAX_CURRENT_A

    config = dict(st.session_state.get("process_adapter_config", {}) or {})
    config.setdefault("bkk_current_limit_a", BKK_DEFAULT_CURRENT_LIMIT_A)
    st.session_state.process_adapter_config = config
    key = f"{prefix}_mb_voltage_current_limit_a"
    # Restore saved configuration before rendering; the callback persists edits
    # before the next rerun, so loaded campaigns cannot inherit a stale widget.
    st.session_state[key] = float(config["bkk_current_limit_a"])
    st.sidebar.number_input(
        "MB current ceiling (A)", min_value=0.001, max_value=BKK_MAX_CURRENT_A,
        step=0.001, format="%.3f", key=key, on_change=_save_current_limit, args=(key,),
        disabled=bool(st.session_state.get("optimization_running", False)),
        help="Current limit for voltage control, not an optimization variable. Default 0.200 A = 200 mA. "
             "Choose a limit validated for your setup; the 8 A maximum is the instrument rating.",
    )
    st.sidebar.caption(
        "Inputs: Voltage (V), Flow Rate (mL/min), Substrate Concentration (mg/L), "
        "Electrolyte Concentration (mol/L), Cell and Electrolyte. "
        "Current density and charge dose are calculated from measured current."
    )


def _save_current_flow_setting(widget_key, config_key):
    config = dict(st.session_state.get("process_adapter_config", {}) or {})
    value = st.session_state[widget_key]
    config[config_key] = float(value) if value is not None else None
    st.session_state.process_adapter_config = config


def _render_current_flow_settings(prefix):
    config = dict(st.session_state.get("process_adapter_config", {}) or {})
    config.setdefault("mb_max_current_a", 0.200)
    st.session_state.process_adapter_config = config
    for config_key, label, default, maximum, step in (
        ("mb_max_current_a", "MB maximum total current (A)", 0.200, 8.0, 0.001),
        ("mb_voltage_ceiling_v", "MB voltage ceiling override (V)", None, 32.0, 0.1),
        ("mb_max_charge_f_mol", "MB maximum applied charge (F/mol)", None, None, 1.0),
    ):
        key = f"{prefix}_{config_key}"
        st.session_state[key] = config.get(config_key, default)
        st.sidebar.number_input(
            label, min_value=0.001, max_value=maximum, step=step, value=default,
            format="%.3f", key=key, on_change=_save_current_flow_setting,
            args=(key, config_key), disabled=bool(st.session_state.get("optimization_running", False)),
        )
    st.sidebar.caption(
        "Inputs: current_density (mA/cm2), flow_rate (mL/min), substrate_concentration (mg/L), "
        "electrolyte_concentration (mol/L), cell (EC1, EC2, EC3). Fixed electrolyte: Na2SO4, SPM port 2. "
        "Applied charge is calculated. Leave voltage override blank to retain the instrument's existing ceiling; "
        "leave maximum charge blank for no additional charge constraint. The 8 A ceiling is the instrument rating. "
        "UV/Vis requires an area calibration over 500-760 nm."
    )
