from __future__ import annotations

import csv
import json
import math
import time
from datetime import datetime, timezone
from pathlib import Path


# ============================================================
# CONSTANTS
# ============================================================

FIXED_ELECTROLYTE = "Na2SO4"
BKK_DEFAULT_MAX_CURRENT_A = 0.200
BKK_MAX_VOLTAGE_V = 32.0
BKK_CURRENT_ABS_TOLERANCE_A = 0.001
BKK_CURRENT_REL_TOLERANCE = 0.05
BKK_VOLTAGE_SET_TAG = "Hitec_OPC_DA20_Server-%3EE_CHEM%3ABKK_P.SETVOLT"

FARADAY_CONSTANT = 96485.33212  # C/mol

# Methylene blue chloride, anhydrous.
# Change if the actual reagent is a hydrate or another form.
MB_MW_G_MOL = 319.85

# Pump 1 concentrated MB stock
MB_STOCK_CONCENTRATION_MG_L = 400.0

# Minimum desired total reaction flow
MIN_TOTAL_FLOW_ML_MIN = 0.45


# ============================================================
# HYDRAULIC TIMING
# ============================================================

# Number of cell volumes used to ensure the selected cell
# contains the new formulation before electrochemistry begins.
PRE_ECHEM_CELL_VOLUMES = 2.0

# Number of electrochemical cell residence times allowed
# after current is switched on before considering the reactor
# response established.
STEADY_STATE_CELL_RESIDENCE_TIMES = 3.0

# TODO:
# Measure tubing/mixer volume between the mixing point
# and the inlet of the electrochemical cell.
UPSTREAM_DEAD_VOLUME_ML = 1.0

# TODO:
# Measure the volume between the electrochemical cell outlet
# and the UV/Vis-waste diversion valve:
#
# outlet tubing
# + gas/liquid separator
# + tubing up to the diversion valve
DOWNSTREAM_DEAD_VOLUME_ML = 1.0

# After switching from waste to UV/Vis, pass this volume through the
# analytical branch before acquisition. Validate against tubing/cell carryover.
UVVIS_FLUSH_VOLUME_ML = 2.0


# ============================================================
# CELL METADATA
# ============================================================

# cell_port is shared by ROT_VALVE (inlet) and the external AMF valve (outlet).
CELL_METADATA = {
    "EC1": {
        "structure": "fin",
        "area_cm2": 4.74,
        "volume_uL": 120.54,
        "gap_mm": 0.254,
        "anode": "graphite",
        "cathode": "stainless steel",
        "bkk_channel": 1,
        "cell_port": 1,
    },

    "EC2": {
        "structure": "meandering",
        "area_cm2": 6.31,
        "volume_uL": 160.38,
        "gap_mm": 0.254,
        "anode": "graphite",
        "cathode": "stainless steel",
        "bkk_channel": 2,
        "cell_port": 2,
    },

    "EC3": {
        "structure": "tangential",
        "area_cm2": 4.85,
        "volume_uL": 123.38,
        "gap_mm": 0.254,
        "anode": "graphite",
        "cathode": "stainless steel",
        "bkk_channel": 3,
        "cell_port": 3,
    },
}


# ============================================================
# ELECTROLYTE METADATA
# ============================================================

# SPM+ internal valve:
#
# port 1 -> waste (homing always expels through port 1)
# port 2 -> Na2SO4
# port 3 -> NaCl
# port 4 -> NaNO3
# port 5 -> reactor delivery
#
# Each new or resumed campaign homes the full SPM through waste port 1 once,
# then rinses with the incoming electrolyte. Later experiments retain/top up
# matching stock.
# Z/Y homing always uses port 1; a prior valve selection cannot redirect it.
#
# Current stock concentration = 0.4 M

ELECTROLYTE_METADATA = {
    "Na2SO4": {
        "spm_port": 2,
        "stock_concentration_M": 0.4,
    },

    "NaCl": {
        "spm_port": 3,
        "stock_concentration_M": 0.4,
    },

    "NaNO3": {
        "spm_port": 4,
        "stock_concentration_M": 0.4,
    },
}

SPM_DELIVERY_PORT = 5
SPM_WASTE_PORT = 1


# ============================================================
# SPM+ SETTINGS
# ============================================================

# IMPORTANT:
# SPMPump class uses uL and uL/min.

SPM_LOADING_FLOW_UL_MIN = 5000.0

# Full 5 mL syringe
SPM_LOAD_VOLUME_UL = 5000.0

# On a change of stock solution, or when the contents are unknown, discard
# the residual volume and rinse twice with 1 mL of the incoming electrolyte.
# These values may also be overridden with spm_* keys in the adapter config.
SPM_RINSE_VOLUME_UL = 1000.0
SPM_RINSE_CYCLES = 2
SPM_DISCARD_FLOW_UL_MIN = 5000.0

# Minimum practical flow of SPM+
SPM_MIN_FLOW_UL_MIN = 50.0


# ============================================================
# HITECH ZANG PUMPS
# ============================================================

# Pump 1 = MB stock
# Pump 2 = dilution water
# Pump 3 = downstream analytical dilution water

PUMP_MB_TAG = (
    "Hitec_OPC_DA20_Server->E_CHEM:PUMP1.W1"
)

PUMP_WATER_TAG = (
    "Hitec_OPC_DA20_Server->E_CHEM:PUMP2.W1"
)

PUMP_ANALYTICAL_DILUTION_TAG = (
    "Hitec_OPC_DA20_Server->E_CHEM:PUMP3.W1"
)
ANALYTICAL_DILUTION_MAX_FLOW_ML_MIN = 3.33
ANALYTICAL_DILUTION_WAIT_S = 10.0
ANALYTICAL_DILUTION_MAX_ATTEMPTS = 6


def uvvis_dilution_settings(runner, parameters):
    """Real UV/VIS experiments start directly, then dilute only if above range."""
    _require_area_mode(runner)
    op = _compute_operating_point(parameters)
    _validate_limits(op, _current_settings(runner))
    saved = dict(getattr(runner, "uvvis_config", {}).get("auto_dilution", {}) or {})
    config = getattr(runner, "adapter_config", {}) or {}
    maximum = config.get("uvvis_dilution_max_flow_ml_min", saved.get(
        "max_water_flow_ml_min", ANALYTICAL_DILUTION_MAX_FLOW_ML_MIN))
    if isinstance(maximum, bool):
        raise ValueError("MB Pump 3 dilution limit must be a number in mL/min.")
    maximum = float(maximum)
    if not math.isfinite(maximum) or not 0 < maximum <= ANALYTICAL_DILUTION_MAX_FLOW_ML_MIN:
        raise ValueError(f"MB Pump 3 dilution limit must be positive and no greater than {ANALYTICAL_DILUTION_MAX_FLOW_ML_MIN:g} mL/min.")
    return {
        "reaction_flow_ml_min": op["total_flow_ml_min"],
        "inlet_concentration_mg_L": op["mb_target_mg_L"],
        "max_water_flow_ml_min": maximum,
        "settle_time_s": config.get("uvvis_dilution_wait_s", saved.get(
            "settle_time_s", ANALYTICAL_DILUTION_WAIT_S)),
        "max_attempts": config.get("uvvis_dilution_max_attempts", saved.get(
            "max_attempts", ANALYTICAL_DILUTION_MAX_ATTEMPTS)),
    }


def set_uvvis_dilution_flow(runner, flow_ml_min):
    """Write/read back Pump 3 in uL/min; return its verified command in mL/min."""
    if runner.simulation_mode != "off" or runner.measurement_backend != "uvvis":
        raise RuntimeError("Automatic UV/VIS dilution is only available in real UV/VIS experiments.")
    flow = float(flow_ml_min)
    maximum = float(runner.uvvis_config.get("auto_dilution", {}).get(
        "max_water_flow_ml_min", ANALYTICAL_DILUTION_MAX_FLOW_ML_MIN))
    if not math.isfinite(flow) or not 0 <= flow <= min(maximum, ANALYTICAL_DILUTION_MAX_FLOW_ML_MIN):
        raise ValueError(f"Pump 3 dilution flow exceeds the configured {min(maximum, ANALYTICAL_DILUTION_MAX_FLOW_ML_MIN):g} mL/min maximum.")
    command = min(maximum * 1000.0, round(flow * 1000.0, 4))
    _required_write(runner, PUMP_ANALYTICAL_DILUTION_TAG, command)
    _verify_opc_values(runner, ((PUMP_ANALYTICAL_DILUTION_TAG, command),), "analytical dilution flow")
    runner._mb_analytical_dilution_flow_ml_min = command / 1000.0
    return command / 1000.0

# Pump 6 uses mL/min (unlike the reagent pumps above, which use uL/min).
PUMP_CLEANING_TAG = "Hitec_OPC_DA20_Server-%3EE_CHEM%3APUMP_6.W1"
# ROT_VALVE is now the cell INLET selector. The external USB AMF valve is
# the matching OUTLET selector. Both use ports 1/2/3 for EC1/EC2/EC3.
# Pump 6 supplies ethanol directly; Pump 2 supplies water.
CELL_INLET_VALVE_TAG = "Hitec_OPC_DA20_Server-%3EE_CHEM%3AROT_VALVE.POS"
CLEANING_FLOW_ML_MIN = 2.0
CLEANING_WATER_PRE_DURATION_S = 90.0
CLEANING_ETHANOL_DURATION_S = 120.0
CLEANING_WATER_POST_DURATION_S = 90.0
CLEANING_PUMP_STOP_SETTLE_S = 5.0

# V_02 selects electrolysis (0) or cleaning (1).
# V_01 independently selects UV/Vis (1) or waste (0).
# Readbacks below confirm OPC command values, not mechanical position sensors.
VALVE_ELECTROLYSIS_TAGS = (
    ("Hitec_OPC_DA20_Server-%3EE_CHEM%3AV_02_CLOSE", 0),
    ("Hitec_OPC_DA20_Server-%3EE_CHEM%3AV_02_OPEN", 0),
)
VALVE_CLEANING_TAGS = tuple((tag, 1 - value) for tag, value in VALVE_ELECTROLYSIS_TAGS)
UVVIS_MEASUREMENT_TAGS = (
    ("Hitec_OPC_DA20_Server-%3EE_CHEM%3AV_01_CLOSE", 1),
    ("Hitec_OPC_DA20_Server-%3EE_CHEM%3AV_01_OPEN", 1),
)
UVVIS_WASTE_TAGS = tuple((tag, 1 - value) for tag, value in UVVIS_MEASUREMENT_TAGS)
POWER_OFF_TAGS = (
    ("Hitec_OPC_DA20_Server-%3EE_CHEM%3ABKK_P.OUTON", 0),
    ("Hitec_OPC_DA20_Server-%3EE_CHEM%3ABKK_P.OUTOFF", 1),
)
FEED_STOP_TAGS = tuple((tag, 0) for tag in (
    PUMP_MB_TAG, PUMP_WATER_TAG, PUMP_ANALYTICAL_DILUTION_TAG,
))
OPC_CONTROL_TIMEOUT_S = 2.0
OPC_CHECK_ATTEMPTS = 3
OPC_CHECK_INTERVAL_S = 0.25


def _required_write(runner, tag, value):
    if runner.opc.write_value(tag, value, timeout=OPC_CONTROL_TIMEOUT_S) is False:
        raise RuntimeError(f"Required OPC write failed: {tag} = {value}.")


def _verify_opc_values(runner, expected, description):
    """Require readable command values before continuing to the next phase."""
    for attempt in range(OPC_CHECK_ATTEMPTS):
        mismatches = []
        for tag, target in expected:
            try:
                value = runner.opc.read_value(tag, timeout=OPC_CONTROL_TIMEOUT_S)
                number = float(value.strip().replace(",", ".")) if isinstance(value, str) else float(value)
                if not math.isfinite(number) or not math.isclose(number, target, abs_tol=1e-6):
                    mismatches.append(f"{tag}: expected {target}, got {value!r}")
            except Exception as exc:
                mismatches.append(f"{tag}: readback unavailable ({exc})")
        if not mismatches:
            return
        if attempt + 1 < OPC_CHECK_ATTEMPTS:
            time.sleep(OPC_CHECK_INTERVAL_S)
    raise RuntimeError(f"Could not verify {description}: " + "; ".join(mismatches))


def _ensure_power_off(runner):
    runner.turn_off_power_supply()
    _verify_opc_values(runner, POWER_OFF_TAGS, "power-supply OFF commands")


def _delay_setting(runner, name, default):
    value = (getattr(runner, "adapter_config", {}) or {}).get(name, default)
    try:
        delay = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be finite and positive, in seconds.") from exc
    if isinstance(value, bool) or not math.isfinite(delay) or delay <= 0:
        raise ValueError(f"{name} must be finite and positive, in seconds.")
    return delay


def _require_ethanol_settled(runner):
    if getattr(runner, "_mb_ethanol_needs_settle", False):
        raise RuntimeError("Ethanol stop/settling is unconfirmed; valve movement is blocked.")


def _settle_after_ethanol_stop(runner):
    """A fixed hold with the ethanol route open, not a pressure measurement."""
    if not getattr(runner, "_mb_ethanol_needs_settle", False):
        return
    delay = _delay_setting(runner, "cleaning_pump_stop_settle_s", CLEANING_PUMP_STOP_SETTLE_S)
    _verify_opc_values(runner, ((PUMP_CLEANING_TAG, 0),), "ethanol pump stopped before settling")
    print(f"Pump 6 stopped; holding the current route for {delay:g} s before switching valves.")
    time.sleep(delay)
    # Keep the pending flag if the stop, hold or subsequent readback fails.
    _verify_opc_values(runner, ((PUMP_CLEANING_TAG, 0),), "ethanol pump stopped after settling")
    runner._mb_ethanol_needs_settle = False


def _set_flow_mode(runner, mode):
    _require_ethanol_settled(runner)
    if mode not in ("electrolysis", "cleaning"):
        raise ValueError(f"Unknown flow mode: {mode!r}.")
    commands = VALVE_ELECTROLYSIS_TAGS if mode == "electrolysis" else VALVE_CLEANING_TAGS
    for tag, value in commands:
        _required_write(runner, tag, value)
    _verify_opc_values(runner, commands, f"{mode} valve commands")
    print(f"Electrolysis/cleaning valve: {mode} mode commands verified.")


def _set_uvvis_route(runner, destination):
    """Move only V_01; preserve the electrolysis and cell-selector positions."""
    _require_ethanol_settled(runner)
    if destination not in ("waste", "uvvis"):
        raise ValueError(f"Unknown UV/VIS destination: {destination!r}.")
    commands = UVVIS_WASTE_TAGS if destination == "waste" else UVVIS_MEASUREMENT_TAGS
    for tag, value in commands:
        _required_write(runner, tag, value)
    _verify_opc_values(runner, commands, f"UV/VIS {destination} route commands")
    print(f"UV/VIS diversion valve: {destination} route commands verified.")


def _uvvis_flush_volume(runner):
    config = getattr(runner, "adapter_config", {}) or {}
    volume = config.get("uvvis_flush_volume_ml", UVVIS_FLUSH_VOLUME_ML)
    if isinstance(volume, bool):
        raise ValueError("UV/VIS flush volume must be finite and positive, in mL.")
    volume = float(volume)
    if not math.isfinite(volume) or volume <= 0:
        raise ValueError("UV/VIS flush volume must be finite and positive, in mL.")
    return volume


def _flush_uvvis_path(runner, op):
    """Switch the stabilized stream to UV/Vis and displace the branch contents."""
    _verify_cell_route(runner, op["cell_port"])
    _verify_opc_values(runner, VALVE_ELECTROLYSIS_TAGS, "electrolysis valve commands")
    # The initial reading is undiluted; Pump 3 starts only for later retries.
    _verify_opc_values(runner, ((PUMP_ANALYTICAL_DILUTION_TAG, 0),),
                       "analytical dilution stopped before UV/VIS flush")
    _set_uvvis_route(runner, "uvvis")
    print(f"UV/VIS branch flush: {op['uvvis_flush_volume_ml']:g} mL at "
          f"{op['total_flow_ml_min']:.6g} mL/min; "
          f"waiting {op['uvvis_flush_time_s']:.2f} s before acquisition.")
    time.sleep(op["uvvis_flush_time_s"])
    _verify_opc_values(runner, UVVIS_MEASUREMENT_TAGS, "UV/VIS uvvis route commands")


def _stop_cleaning_pump(runner):
    _required_write(runner, PUMP_CLEANING_TAG, 0)
    _verify_opc_values(runner, ((PUMP_CLEANING_TAG, 0),), "cleaning pump stopped")
    runner._mb_cleaning_active = False
    _settle_after_ethanol_stop(runner)


def _stop_reagent_feeds(runner):
    errors = []
    for tag, value in FEED_STOP_TAGS:
        try:
            _required_write(runner, tag, value)
        except Exception as exc:
            errors.append(exc)
    if errors:
        raise RuntimeError("Could not stop all reagent feeds: " + "; ".join(map(str, errors))) from errors[0]
    _verify_opc_values(runner, FEED_STOP_TAGS, "reagent feeds stopped")


# ============================================================
# BKK CHANNEL TAGS
# ============================================================

BKK_CHANNEL_TAGS = {
    1: "Hitec_OPC_DA20_Server->E_CHEM:BKK_USER_DEFINE.CHANNEL1",
    2: "Hitec_OPC_DA20_Server->E_CHEM:BKK_USER_DEFINE.CHANNEL2",
    3: "Hitec_OPC_DA20_Server->E_CHEM:BKK_USER_DEFINE.CHANNEL3",
}
BKK_CHANNEL_SWITCH_DELAY_S = 1.0
BKK_CURRENT_SETTLE_S = 3.0
BKK_CURRENT_SET_TAG = "Hitec_OPC_DA20_Server-%3EE_CHEM%3ABKK_P.SETCURR"

# Read-only electrical snapshots attached to each UV/Vis spectrum.
BKK_TELEMETRY_TAGS = (
    ("BKK Set Voltage (V)", "Hitec_OPC_DA20_Server->E_CHEM:BKK_P.SETVOLT"),
    ("BKK Read Voltage (V)", "Hitec_OPC_DA20_Server->E_CHEM:BKK_P.VOLT"),
    ("BKK Set Current (A)", "Hitec_OPC_DA20_Server->E_CHEM:BKK_P.SETCURR"),
    ("BKK Read Current (A)", "Hitec_OPC_DA20_Server->E_CHEM:BKK_P.CURR"),
)
BKK_TELEMETRY_TIMEOUT_S = 1.0


def _read_bkk_snapshot(runner):
    """Read the four BKK tags, preserving unavailable values as None."""
    snapshot = {column: None for column, _ in BKK_TELEMETRY_TAGS}
    snapshot["BKK Telemetry Start (UTC)"] = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    errors = {}
    for column, tag in BKK_TELEMETRY_TAGS:
        try:
            value = runner.opc.read_value(tag, timeout=BKK_TELEMETRY_TIMEOUT_S)
            if value is None or isinstance(value, bool):
                raise ValueError("No numeric OPC value returned.")
            number = float(value.strip().replace(",", ".")) if isinstance(value, str) else float(value)
            if not math.isfinite(number):
                raise ValueError("OPC value is not finite.")
            snapshot[column] = number
        except Exception as exc:
            errors[column] = f"{type(exc).__name__}: {exc}"
    snapshot["BKK Telemetry End (UTC)"] = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    snapshot["BKK Telemetry Status"] = (
        "ok" if not errors else "unavailable" if len(errors) == len(BKK_TELEMETRY_TAGS) else "partial")
    snapshot["BKK Telemetry Errors"] = json.dumps(errors, sort_keys=True) if errors else ""
    if errors:
        print(f"BKK telemetry {snapshot['BKK Telemetry Status']}: " + ", ".join(errors))
    return snapshot


def _positive_number(value, description):
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{description} must be a finite positive number.") from exc
    if isinstance(value, bool) or not math.isfinite(number) or number <= 0:
        raise ValueError(f"{description} must be a finite positive number.")
    return number


# ============================================================
# LOGGING
# ============================================================

LOG_FILE = Path("MB_current_density_flow_experiment_log.csv")


# ============================================================
# BO PARAMETERS
# ============================================================

def required_parameter_keys():
    return ["current_density", "flow_rate", "substrate_concentration", "electrolyte_concentration", "cell"]


# ============================================================
# OPERATING POINT CALCULATION
# ============================================================

def _compute_operating_point(parameters):
    """Five-variable, constant-current MB operation with fixed Na2SO4.

    current_density (mA/cm2), flow_rate (mL/min), substrate_concentration
    (mg/L), electrolyte_concentration (mol/L), and cell (EC1/EC2/EC3).
    Charge is derived; Pump 3 is downstream and excluded from reactor flow.
    """

    # --------------------------------------------------------
    # Read BO parameters
    # --------------------------------------------------------

    current_density = _positive_number(parameters["current_density"], "current_density (mA/cm2)")
    total_flow_ml_min = _positive_number(parameters["flow_rate"], "flow_rate (mL/min)")
    for key in ("substrate_concentration", "electrolyte_concentration"):
        _positive_number(parameters[key], key)

    mb_target_mg_L = float(
        parameters["substrate_concentration"]
    )

    electrolyte_target_M = float(
        parameters["electrolyte_concentration"]
    )

    cell_name = str(
        parameters["cell"]
    )

    electrolyte_name = FIXED_ELECTROLYTE
    for obsolete in ("Voltage", "applied_charge", "electrolyte"):
        if obsolete in parameters:
            raise ValueError(f"{obsolete} is not an input of MB_current_density_flow; start a new five-variable campaign.")


    # --------------------------------------------------------
    # Validate categorical variables
    # --------------------------------------------------------

    if cell_name not in CELL_METADATA:
        raise ValueError(
            f"Unknown cell '{cell_name}'. "
            f"Available cells: {list(CELL_METADATA)}"
        )

    if electrolyte_name not in ELECTROLYTE_METADATA:
        raise ValueError(
            f"Unknown electrolyte '{electrolyte_name}'. "
            f"Available electrolytes: "
            f"{list(ELECTROLYTE_METADATA)}"
        )


    # --------------------------------------------------------
    # Validate continuous variables
    # --------------------------------------------------------


    if mb_target_mg_L <= 0:
        raise ValueError(
            "substrate_concentration must be > 0 mg/L."
        )

    if mb_target_mg_L >= MB_STOCK_CONCENTRATION_MG_L:
        raise ValueError(
            "Target MB concentration must be lower than "
            "the MB stock concentration."
        )

    if electrolyte_target_M <= 0:
        raise ValueError(
            "electrolyte_concentration must be > 0 mol/L."
        )


    # --------------------------------------------------------
    # Selected cell metadata
    # --------------------------------------------------------

    cell = CELL_METADATA[cell_name]

    electrode_area_cm2 = float(
        cell["area_cm2"]
    )

    cell_volume_uL = float(
        cell["volume_uL"]
    )

    cell_volume_ml = (
        cell_volume_uL / 1000.0
    )

    bkk_channel = int(
        cell["bkk_channel"]
    )

    cell_port = int(
        cell["cell_port"]
    )


    # --------------------------------------------------------
    # Selected electrolyte metadata
    # --------------------------------------------------------

    electrolyte = ELECTROLYTE_METADATA[
        electrolyte_name
    ]

    electrolyte_stock_M = float(
        electrolyte["stock_concentration_M"]
    )

    electrolyte_spm_port = int(
        electrolyte["spm_port"]
    )

    if electrolyte_target_M >= electrolyte_stock_M:
        raise ValueError(
            "Target electrolyte concentration must be lower "
            "than the electrolyte stock concentration."
        )


    # ========================================================
    # 2. MB mg/L -> mM
    # ========================================================

    # Numerically:
    #
    # mM = mg/L / molecular weight [g/mol]

    mb_target_mM = (
        mb_target_mg_L
        / MB_MW_G_MOL
    )


    # Reactor flow is supplied directly. Pump 3 remains downstream and excluded.
    if total_flow_ml_min <= 0:
        raise ValueError(
            "Computed total flow is <= 0 mL/min."
        )

    if total_flow_ml_min < MIN_TOTAL_FLOW_ML_MIN:
        raise ValueError(
            f"Computed total flow "
            f"({total_flow_ml_min:.3f} mL/min) "
            f"is below minimum allowed flow "
            f"({MIN_TOTAL_FLOW_ML_MIN:.3f} mL/min)."
        )


    # ========================================================
    # 4. PUMP 1 — MB STOCK
    # ========================================================

    flow_mb_ml_min = (
        total_flow_ml_min
        * mb_target_mg_L
        / MB_STOCK_CONCENTRATION_MG_L
    )


    # ========================================================
    # 5. SPM+ — ELECTROLYTE STOCK
    # ========================================================

    flow_electrolyte_ml_min = (
        total_flow_ml_min
        * electrolyte_target_M
        / electrolyte_stock_M
    )

    flow_electrolyte_uL_min = (
        flow_electrolyte_ml_min
        * 1000.0
    )


    # ========================================================
    # 6. PUMP 2 — WATER
    # ========================================================

    flow_water_ml_min = (
        total_flow_ml_min
        - flow_mb_ml_min
        - flow_electrolyte_ml_min
    )


    # ========================================================
    # 7. FEASIBILITY CHECKS
    # ========================================================

    if flow_mb_ml_min <= 0:
        raise ValueError(
            "Computed MB flow must be > 0."
        )

    if flow_electrolyte_ml_min <= 0:
        raise ValueError(
            "Computed electrolyte flow must be > 0."
        )

    if flow_water_ml_min < 0:
        raise ValueError(
            "Computed water flow is negative. "
            "The requested concentrations cannot be produced "
            "from the selected stock solutions."
        )

    if flow_electrolyte_uL_min < SPM_MIN_FLOW_UL_MIN:
        raise ValueError(
            f"SPM+ electrolyte flow "
            f"({flow_electrolyte_uL_min:.1f} uL/min) "
            f"is below practical minimum "
            f"({SPM_MIN_FLOW_UL_MIN:.1f} uL/min)."
        )


    # ========================================================
    # 8. MASS BALANCE
    # ========================================================

    calculated_total_flow = (
        flow_mb_ml_min
        + flow_water_ml_min
        + flow_electrolyte_ml_min
    )

    if abs(
        calculated_total_flow
        - total_flow_ml_min
    ) > 1e-9:
        raise RuntimeError(
            "Internal flow mass-balance error."
        )


    # ========================================================
    # 9. CELL RESIDENCE TIME
    # ========================================================

    residence_time_cell_s = (
        cell_volume_ml
        / total_flow_ml_min
        * 60.0
    )


    # ========================================================
    # 10. PRE-ELECTROCHEMISTRY FLUSH TIME
    # ========================================================

    # Flush:
    #
    # upstream tubing/mixer volume
    # +
    # N cell volumes

    pre_echem_flush_volume_ml = (
        UPSTREAM_DEAD_VOLUME_ML
        + PRE_ECHEM_CELL_VOLUMES
        * cell_volume_ml
    )

    pre_echem_flush_time_s = (
        pre_echem_flush_volume_ml
        / total_flow_ml_min
        * 60.0
    )


    # ========================================================
    # 11. POST-CURRENT / UV-VIS WAIT
    # ========================================================

    downstream_transport_time_s = (
        DOWNSTREAM_DEAD_VOLUME_ML
        / total_flow_ml_min
        * 60.0
    )

    electrochemical_stabilization_time_s = (
        STEADY_STATE_CELL_RESIDENCE_TIMES
        * residence_time_cell_s
    )

    measurement_ready_time_s = (
        electrochemical_stabilization_time_s
        + downstream_transport_time_s
    )


    # ========================================================
    # 12. ESTIMATE SPM+ CAPACITY
    # ========================================================

    spm_available_time_min = (
        SPM_LOAD_VOLUME_UL
        / flow_electrolyte_uL_min
    )


    # ========================================================
    # RETURN OPERATING POINT
    # ========================================================

    total_current_A = current_density * electrode_area_cm2 / 1000.0
    if not math.isfinite(total_current_A) or not 0 < total_current_A <= 8.0:
        raise ValueError("Calculated current must be positive and no greater than the BKK 9140's 8 A rating.")
    if round(total_current_A, 4) <= 0:
        raise ValueError("Calculated current is below OPC command resolution.")
    applied_charge = total_current_A * 60.0 * 1e6 / (FARADAY_CONSTANT * mb_target_mM * total_flow_ml_min)
    if not math.isfinite(applied_charge):
        raise ValueError("Calculated applied charge is not finite.")
    return {
        # Requested BO variables
        "cell": cell_name,
        "electrolyte": electrolyte_name,

        "current_density_mA_cm2": current_density,
        "total_current_A": total_current_A,
        "total_current_mA": total_current_A * 1000.0,
        "current_command_A": round(round(total_current_A, 5), 4),
        "applied_charge_F_mol": applied_charge,

        "mb_target_mg_L":
            mb_target_mg_L,

        "electrolyte_target_M":
            electrolyte_target_M,

        # Cell metadata
        "structure":
            cell["structure"],

        "electrode_area_cm2":
            electrode_area_cm2,

        "cell_volume_uL":
            cell_volume_uL,

        "gap_mm":
            cell["gap_mm"],

        "bkk_channel":
            bkk_channel,

        "cell_port":
            cell_port,

        # Electrolyte metadata
        "electrolyte_stock_M":
            electrolyte_stock_M,

        "electrolyte_spm_port":
            electrolyte_spm_port,

        "spm_delivery_port":
            SPM_DELIVERY_PORT,

        # Concentration
        "mb_target_mM":
            mb_target_mM,

        # Flows
        "total_flow_ml_min":
            total_flow_ml_min,

        "flow_mb_ml_min":
            flow_mb_ml_min,

        "flow_water_ml_min":
            flow_water_ml_min,

        "flow_electrolyte_ml_min":
            flow_electrolyte_ml_min,

        "flow_electrolyte_uL_min":
            flow_electrolyte_uL_min,

        # Hydraulics
        "residence_time_cell_s":
            residence_time_cell_s,

        "pre_echem_flush_volume_ml":
            pre_echem_flush_volume_ml,

        "pre_echem_flush_time_s":
            pre_echem_flush_time_s,

        "downstream_transport_time_s":
            downstream_transport_time_s,

        "electrochemical_stabilization_time_s":
            electrochemical_stabilization_time_s,

        "measurement_ready_time_s":
            measurement_ready_time_s,

        # SPM+
        "spm_available_time_min":
            spm_available_time_min,
    }


# ============================================================
# CELL SELECTION
# ============================================================

def _verify_cell_route(runner, cell_port):
    """Check the OPC inlet command and the AMF outlet's reported position."""
    _verify_opc_values(runner, ((CELL_INLET_VALVE_TAG, cell_port),),
                       f"cell inlet port {cell_port}")
    valve = getattr(runner, "cell_valve", None)
    if valve is None:
        raise RuntimeError("AMF cell outlet valve is not configured.")
    detail = "no position reported"
    for attempt in range(OPC_CHECK_ATTEMPTS):
        try:
            position = valve.get_position()
            if not isinstance(position, bool) and float(position) == cell_port:
                return
            detail = f"reported {position!r}"
        except Exception as exc:
            detail = f"position unavailable ({exc})"
        if attempt + 1 < OPC_CHECK_ATTEMPTS:
            time.sleep(OPC_CHECK_INTERVAL_S)
    raise RuntimeError(f"Could not verify AMF cell outlet port {cell_port}: {detail}.")


def _select_cell(runner, cell_port):
    """Select matching inlet/outlet paths with power and all feeds stopped."""
    _require_ethanol_settled(runner)
    if isinstance(cell_port, bool) or not isinstance(cell_port, int) or cell_port not in (1, 2, 3):
        raise ValueError("Cell routing port must be 1, 2 or 3.")

    if not hasattr(runner, "cell_valve") or runner.cell_valve is None:
        raise RuntimeError(
            "AMF cell outlet valve is not configured."
        )

    _verify_opc_values(runner, POWER_OFF_TAGS + FEED_STOP_TAGS + ((PUMP_CLEANING_TAG, 0),),
                       "power and pumps stopped before cell routing")
    runner.spm.get_syringe_state()
    runner._mb_selected_cell_port = None
    runner.move_cell_valve(cell_port)
    _required_write(runner, CELL_INLET_VALVE_TAG, cell_port)
    _verify_cell_route(runner, cell_port)
    runner._mb_selected_cell_port = cell_port
    print(f"Cell routing verified: ROT_VALVE inlet port {cell_port}; AMF outlet port {cell_port}.")


# ============================================================
# BKK CHANNEL SELECTION
# ============================================================

def _bkk_channel_commands(selected_channel):
    if isinstance(selected_channel, bool) or not isinstance(selected_channel, int) or selected_channel not in BKK_CHANNEL_TAGS:
        raise ValueError(f"Invalid BKK channel: {selected_channel}")
    return tuple((tag, int(channel == selected_channel)) for channel, tag in BKK_CHANNEL_TAGS.items())


def _verify_bkk_channel(runner, selected_channel):
    _verify_opc_values(runner, _bkk_channel_commands(selected_channel),
                       f"BKK channel {selected_channel} selected exclusively")


def _select_bkk_channel(runner, selected_channel):
    """Break before make: output off, all flags zero, delay, then one flag on."""
    _bkk_channel_commands(selected_channel)  # Validate before touching hardware.
    delay = _delay_setting(runner, "bkk_channel_switch_delay_s", BKK_CHANNEL_SWITCH_DELAY_S)
    _verify_opc_values(runner, POWER_OFF_TAGS, "power OFF before BKK channel selection")
    runner._mb_selected_bkk_channel = None
    errors = []
    for tag in BKK_CHANNEL_TAGS.values():
        try:
            _required_write(runner, tag, 0)
        except Exception as exc:
            errors.append(exc)
    if errors:
        raise RuntimeError("Could not clear all BKK channels: " + "; ".join(map(str, errors))) from errors[0]
    _verify_opc_values(runner, tuple((tag, 0) for tag in BKK_CHANNEL_TAGS.values()),
                       "all BKK channels OFF before selection")
    print(f"All BKK channel flags are zero; waiting {delay:g} s before selecting channel {selected_channel}.")
    time.sleep(delay)
    _verify_opc_values(runner, POWER_OFF_TAGS, "power OFF before enabling selected BKK channel")
    _verify_opc_values(runner, tuple((tag, 0) for tag in BKK_CHANNEL_TAGS.values()),
                       "all BKK channels remain OFF before selection")
    _required_write(runner, BKK_CHANNEL_TAGS[selected_channel], 1)
    _verify_bkk_channel(runner, selected_channel)
    runner._mb_selected_bkk_channel = selected_channel
    print(f"BKK channel {selected_channel} command selected exclusively; output remains OFF.")


# ============================================================
# SPM+ PREPARATION
# ============================================================

def _invalidate_spm_contents(runner):
    # Contents are deliberately kept only on the live runner. A new/resumed
    # runner must not infer the physical syringe contents from saved results.
    runner._mb_spm_contents = None


def _spm_refill_settings(runner, spm):
    config = getattr(runner, "adapter_config", {}) or {}
    waste = config.get("spm_waste_port", SPM_WASTE_PORT)
    cycles = config.get("spm_rinse_cycles", SPM_RINSE_CYCLES)
    rinse = float(config.get("spm_rinse_volume_uL", SPM_RINSE_VOLUME_UL))
    target = float(SPM_LOAD_VOLUME_UL)
    capacity = float(spm.syringe_volume)
    if isinstance(waste, bool) or not isinstance(waste, int) or waste < 1:
        raise ValueError("SPM waste port must be a positive integer.")
    if waste != 1:
        raise ValueError("SPM startup homing always expels through port 1; connect waste to port 1 and set spm_waste_port to 1.")
    source_ports = {data["spm_port"] for data in ELECTROLYTE_METADATA.values()}
    if waste == SPM_DELIVERY_PORT or waste in source_ports:
        raise ValueError("SPM waste must use a separate port from electrolyte sources and reactor delivery.")
    if isinstance(cycles, bool) or not isinstance(cycles, int) or cycles < 1:
        raise ValueError("Configure at least one SPM rinse cycle before changing electrolyte.")
    if not math.isfinite(capacity) or not math.isfinite(target) or not 0 < target <= capacity:
        raise ValueError("SPM fill target must fit within the configured syringe capacity.")
    if not math.isfinite(rinse) or not 0 < rinse <= capacity:
        raise ValueError("SPM rinse volume must be positive and fit within the syringe.")
    return waste, rinse, cycles, target


def _prepare_spm_electrolyte(runner, op):
    """Home once at startup; retain matching stock or empty/rinse on a change."""
    spm = getattr(runner, "spm", None)
    if spm is None:
        raise RuntimeError("runner.spm is not configured.")

    try:
        waste, rinse, cycles, target = _spm_refill_settings(runner, spm)
        _initialize_spm_campaign(runner, waste)
        state = spm.get_syringe_state()
        # A different source or stock concentration also requires a changeover.
        identity = (op["electrolyte"], float(op["electrolyte_stock_M"]), op["electrolyte_spm_port"])
        previous = getattr(runner, "_mb_spm_contents", None)
        remaining = state["volume_uL"]
        _invalidate_spm_contents(runner)

        if previous == identity:
            print(
                f"SPM+: retaining {identity[0]} ({identity[1]:g} M stock); "
                f"{remaining:.2f} µL remains, topping up to {target:.0f} µL."
            )
            if remaining > target + state["tolerance_uL"]:
                raise RuntimeError("SPM contains more than the fill target; reset it via waste before reuse.")
        else:
            reason = "contents unknown" if previous is None else f"changing stock from {previous[0]} to {identity[0]}"
            print(f"SPM+: {reason}; emptying through waste port {waste}.")
            runner.move_spm_valve(waste)
            runner.set_spm_flow(SPM_DISCARD_FLOW_UL_MIN)
            runner.move_spm_to_volume(0.0)
            for cycle in range(1, cycles + 1):
                print(f"SPM+: rinse {cycle}/{cycles}, {rinse:.0f} µL of incoming {identity[0]} to waste.")
                runner.move_spm_valve(identity[2])
                runner.set_spm_flow(SPM_LOADING_FLOW_UL_MIN)
                runner.move_spm_to_volume(rinse)
                runner.move_spm_valve(waste)
                runner.set_spm_flow(SPM_DISCARD_FLOW_UL_MIN)
                runner.move_spm_to_volume(0.0)

        runner.move_spm_valve(identity[2])
        runner.set_spm_flow(SPM_LOADING_FLOW_UL_MIN)
        # Absolute target: a partly full syringe receives only the missing volume.
        runner.move_spm_to_volume(target)
        runner.move_spm_valve(SPM_DELIVERY_PORT)
        runner.set_spm_flow(op["flow_electrolyte_uL_min"])
        runner._mb_spm_contents = identity
        runner._mb_spm_delivery_active = False
        print(f"SPM+: ready with {target:.0f} µL of {identity[0]}; delivery flow {op['flow_electrolyte_uL_min']:.1f} µL/min.")
    except Exception:
        _invalidate_spm_contents(runner)
        raise


def _initialize_spm_campaign(runner, waste):
    if not getattr(runner, "_mb_spm_initialized", False):
        _invalidate_spm_contents(runner)
        print("SPM+: first preparation of this campaign; homing the syringe to waste.")
        runner.home_spm_to_waste(waste_port=waste)
        runner._mb_spm_delivery_active = False
        runner._mb_spm_initialized = True
    elif getattr(runner, "_mb_spm_delivery_active", False):
        _stop_spm_delivery(runner)
    runner.spm.get_syringe_state()  # Refuse valve-mode changes with an uncertain pump.


# ============================================================
# START SPM+ DELIVERY
# ============================================================

def _start_spm_delivery(runner):
    """Use the SDK's nonblocking movement; keep all serial access on one thread."""
    if getattr(runner, "_mb_spm_delivery_active", False):
        raise RuntimeError("SPM delivery is already active.")
    if getattr(runner, "_mb_spm_contents", None) is None:
        raise RuntimeError("SPM contents are unknown; prepare the electrolyte before delivery.")
    try:
        state = runner.spm.get_syringe_state()
        if state["volume_uL"] <= state["tolerance_uL"]:
            raise RuntimeError("SPM syringe is empty; delivery cannot start.")
        runner._mb_spm_delivery_active = True
        runner.move_spm_to_volume(0.0, block=False)
        print("SPM+ electrolyte delivery started (nonblocking command).")
    except Exception:
        _invalidate_spm_contents(runner)
        raise


# ============================================================
# STOP SPM+
# ============================================================

def _stop_spm_delivery(runner, best_effort=False):
    """
    Stop SPM+ immediately, leaving the remaining liquid
    inside the syringe.
    """

    if getattr(runner, "spm", None) is None:
        return

    try:
        state = runner.stop_spm()
        runner._mb_spm_delivery_active = False
        print(f"SPM+ electrolyte delivery stopped; {state['volume_uL']:.2f} µL retained.")
        return state

    except Exception as exc:
        _invalidate_spm_contents(runner)
        print(f"Warning: could not verify SPM+ stop: {exc}")
        if not best_effort:
            raise RuntimeError("SPM stop/status could not be verified; refill is blocked.") from exc


# ============================================================
# SAFE SHUTDOWN
# ============================================================

def emergency_shutdown(runner):
    """
    Best-effort safe shutdown.

    Called if hardware preparation fails and can also be
    called by the runner after other experiment errors.
    """

    _invalidate_spm_contents(runner)
    runner._mb_feed_shutdown_confirmed = False
    print("")
    print("!!! SAFE SHUTDOWN STARTED !!!")

    # Power supply OFF first
    try:
        runner.turn_off_power_supply()
        print("Power supply OFF.")
    except Exception as exc:
        print(
            f"Warning: power supply shutdown failed: {exc}"
        )

    # Pump 1 OFF
    try:
        runner.opc.write_value(
            PUMP_MB_TAG,
            0
        )
        print("Pump 1 stopped.")
    except Exception as exc:
        print(
            f"Warning: Pump 1 stop failed: {exc}"
        )

    # Pump 2 OFF
    try:
        runner.opc.write_value(
            PUMP_WATER_TAG,
            0
        )
        print("Pump 2 stopped.")
    except Exception as exc:
        print(
            f"Warning: Pump 2 stop failed: {exc}"
        )

    # Pump 3 OFF
    try:
        runner.opc.write_value(
            PUMP_ANALYTICAL_DILUTION_TAG,
            0
        )
        print("Pump 3 stopped.")
    except Exception as exc:
        print(
            f"Warning: Pump 3 stop failed: {exc}"
        )

    # SPM+ stop
    _stop_spm_delivery(
        runner, best_effort=True
    )

    try:
        _stop_cleaning_pump(runner)
    except Exception as exc:
        print(f"Warning: cleaning-pump stop could not be verified: {exc}")

    # Do not delay power/feed shutdown for an analytical-valve failure.
    try:
        _set_uvvis_route(runner, "waste")
    except Exception as exc:
        print(f"Warning: UV/VIS waste route could not be verified: {exc}")

    print("!!! SAFE SHUTDOWN ATTEMPT COMPLETE — CHECK ANY WARNINGS ABOVE !!!")
    print("")


# ============================================================
# LOGGING
# ============================================================

def _log_operating_point(op, status="prepared", error_message="", electrical=None):
    row = {
        "Timestamp (UTC)": datetime.now(timezone.utc).isoformat(), "Status": status, "Error": error_message,
        "Cell": op["cell"], "Electrolyte": op["electrolyte"],
        "Current Density (mA/cm2)": op["current_density_mA_cm2"],
        "Requested Current (A)": op["total_current_A"], "Commanded Current (A)": op["current_command_A"],
        "Reactor Flow (mL/min)": op["total_flow_ml_min"], "Inlet MB (mg/L)": op["mb_target_mg_L"],
        "Electrolyte Concentration (mol/L)": op["electrolyte_target_M"],
        "Nominal Applied Charge (F/mol)": op["applied_charge_F_mol"], "Residence Time (s)": op["residence_time_cell_s"],
        "Measured Current (A)": None, "Measured Voltage (V)": None,
        "Measured Current Density (mA/cm2)": None, "Estimated Applied Charge (F/mol)": None,
        "Electrical Accepted": None, "Electrical Status": "",
    }
    if electrical:
        for key in tuple(row):
            if key in electrical:
                row[key] = electrical[key]
    exists = LOG_FILE.exists() and LOG_FILE.stat().st_size > 0
    with LOG_FILE.open("a", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(row))
        if not exists:
            writer.writeheader()
        writer.writerow(row)


# ============================================================
# EXPERIMENT SUMMARY
# ============================================================

def _print_operating_point(op):

    print("")
    print("=" * 65)
    print("METHYLENE BLUE ELECTROOXIDATION")
    print("=" * 65)

    print(
        f"Cell                  = {op['cell']}"
    )

    print(
        f"Structure             = {op['structure']}"
    )

    print(
        f"Cell inlet/outlet     = {op['cell_port']} / {op['cell_port']}"
    )

    print(
        f"Electrode area        = "
        f"{op['electrode_area_cm2']:.3f} cm2"
    )

    print(
        f"Cell volume           = "
        f"{op['cell_volume_uL']:.2f} uL"
    )

    print(
        f"Electrolyte           = "
        f"{op['electrolyte']}"
    )

    print(
        f"SPM source port       = "
        f"{op['electrolyte_spm_port']}"
    )

    print(
        f"BKK channel           = "
        f"{op['bkk_channel']}"
    )

    print("")
    print("--- ELECTROCHEMISTRY ---")

    print(
        f"Current density       = "
        f"{op['current_density_mA_cm2']:.3f} mA/cm2"
    )

    print(
        f"Total current         = "
        f"{op['total_current_mA']:.3f} mA"
    )

    print(
        f"Applied charge        = "
        f"{op['applied_charge_F_mol']:.3f} F/mol"
    )

    print("")
    print("--- CONCENTRATIONS ---")

    print(
        f"MB target             = "
        f"{op['mb_target_mg_L']:.2f} mg/L"
    )

    print(
        f"Electrolyte target    = "
        f"{op['electrolyte_target_M']:.4f} M"
    )

    print("")
    print("--- FLOWS ---")

    print(
        f"Total flow            = "
        f"{op['total_flow_ml_min']:.4f} mL/min"
    )

    print(
        f"Pump 1 MB             = "
        f"{op['flow_mb_ml_min']:.4f} mL/min"
    )

    print(
        f"Pump 2 water          = "
        f"{op['flow_water_ml_min']:.4f} mL/min"
    )

    print(
        f"SPM+ electrolyte      = "
        f"{op['flow_electrolyte_ml_min']:.4f} mL/min "
        f"({op['flow_electrolyte_uL_min']:.1f} uL/min)"
    )

    print("")
    print("--- TIMING ---")

    print(
        f"Cell residence time   = "
        f"{op['residence_time_cell_s']:.2f} s"
    )

    print(
        f"Pre-echem flush time  = "
        f"{op['pre_echem_flush_time_s']:.2f} s"
    )

    print(
        f"Measurement wait      = "
        f"{op['measurement_ready_time_s']:.2f} s"
    )

    print(
        f"SPM capacity          = "
        f"{op['spm_available_time_min']:.2f} min"
    )

    print("=" * 65)


# ============================================================
# HARDWARE PREPARATION
# ============================================================

def prepare_hardware(
    runner,
    parameters
):
    """
    Configure the MB electrochemical experiment.

    Sequence
    --------
    1. Compute operating point.
    2. Print and log conditions.
    3. Exit before hardware movement in full simulation.
    4. Ensure PSU and feed pumps OFF; initialize the SPM once via waste.
    5. Establish/read back electrolysis mode; select matching inlet/outlet ports
       and the exclusive BKK channel with PSU OFF, before starting any feeds.
    6. Load selected electrolyte into SPM+.
    7. Set Pump 1 MB flow.
    8. Set Pump 2 water flow.
    9. Start SPM+ electrolyte flow.
    10. Flush upstream path + selected cell.
    11. Recheck cell routes and exclusive BKK channel.
    12. Set/read back current, then wait for the setpoint to settle.
    13. Turn PSU ON.
    14. Wait to waste until the new electrochemical condition should
        have reached the diversion valve.
    15. Switch V_01 to UV/Vis and flush the analytical branch before acquisition.
    """

    op = _compute_operating_point(
        parameters
    )

    _require_area_mode(runner)
    op.update(_current_settings(runner))
    _validate_limits(op, op)
    runner.last_protocol_result_fields = {}
    op["uvvis_flush_volume_ml"] = _uvvis_flush_volume(runner)
    op["uvvis_flush_time_s"] = 60.0 * op["uvvis_flush_volume_ml"] / op["total_flow_ml_min"]
    op["bkk_channel_switch_delay_s"] = _delay_setting(runner, "bkk_channel_switch_delay_s", BKK_CHANNEL_SWITCH_DELAY_S)
    op["bkk_current_settle_s"] = _delay_setting(runner, "bkk_current_settle_s", BKK_CURRENT_SETTLE_S)

    _print_operating_point(
        op
    )

    # --------------------------------------------------------
    # Full simulation
    # --------------------------------------------------------

    if runner.simulation_mode not in [
        "off",
        "hybrid",
    ]:

        print(
            "Full simulation mode: "
            "hardware commands skipped."
        )

        _log_operating_point(
            op,
            status="simulation"
        )

        return op


    # --------------------------------------------------------
    # Real / hybrid hardware preparation
    # --------------------------------------------------------

    try:
        runner._mb_feed_shutdown_confirmed = False

        # ====================================================
        # 1. POWER SUPPLY OFF
        # ====================================================

        print(
            "Ensuring power supply is OFF..."
        )

        _ensure_power_off(runner)
        _stop_cleaning_pump(runner)
        _stop_reagent_feeds(runner)
        _set_uvvis_route(runner, "waste")
        waste, _, _, _ = _spm_refill_settings(runner, runner.spm)
        _initialize_spm_campaign(runner, waste)
        _set_flow_mode(runner, "electrolysis")


        # ====================================================
        # 2. SELECT CELL
        # ====================================================

        print(
            f"Selecting {op['cell']} "
            f"on inlet and outlet port "
            f"{op['cell_port']}..."
        )

        _select_cell(
            runner,
            op["cell_port"]
        )
        _select_bkk_channel(runner, op["bkk_channel"])


        # ====================================================
        # 3. PREPARE SPM+
        # ====================================================

        _prepare_spm_electrolyte(
            runner,
            op
        )

        _verify_opc_values(runner, VALVE_ELECTROLYSIS_TAGS + UVVIS_WASTE_TAGS,
                           "electrolysis and waste route before reaction feeds")


        # ====================================================
        # 4. PUMP 1 — MB
        # ====================================================

        pump1_uL_min = round(
            op["flow_mb_ml_min"]
            * 1000.0,
            0
        )

        print(
            f"Setting Pump 1 MB = "
            f"{pump1_uL_min:.0f} uL/min"
        )

        runner.opc.write_value(
            PUMP_MB_TAG,
            pump1_uL_min
        )


        # ====================================================
        # 5. PUMP 2 — WATER
        # ====================================================

        pump2_uL_min = round(
            op["flow_water_ml_min"]
            * 1000.0,
            0
        )

        print(
            f"Setting Pump 2 water = "
            f"{pump2_uL_min:.0f} uL/min"
        )

        runner.opc.write_value(
            PUMP_WATER_TAG,
            pump2_uL_min
        )


        # ====================================================
        # 6. START ELECTROLYTE
        # ====================================================

        print(
            "Starting SPM+ electrolyte delivery..."
        )

        _start_spm_delivery(
            runner
        )


        # ====================================================
        # 7. PRE-ELECTROCHEMISTRY FLUSH
        # ====================================================

        print(
            f"Flushing upstream path and "
            f"{PRE_ECHEM_CELL_VOLUMES:.1f} cell volumes "
            f"for "
            f"{op['pre_echem_flush_time_s']:.1f} s..."
        )

        time.sleep(
            op["pre_echem_flush_time_s"]
        )


        # ====================================================
        # 8. RECHECK CELL ROUTING AND BKK CHANNEL (NO LATE SWITCHING)
        # ====================================================

        _verify_cell_route(runner, op["cell_port"])

        _verify_bkk_channel(runner, op["bkk_channel"])
        _verify_opc_values(runner, POWER_OFF_TAGS, "power OFF before setting current")


        # ====================================================
        # 9. SET CURRENT
        # ====================================================

        print(
            f"Setting current = "
            f"{op['total_current_A']:.6f} A"
        )

        # Match the existing set_current rounding, then OPCClient's 4-decimal
        # write precision. Readback checks the OPC command, not actual output.
        current_command = round(op["total_current_A"], 5)
        current_readback = round(current_command, 4)
        if op["voltage_ceiling_V"] is not None:
            _required_write(runner, BKK_VOLTAGE_SET_TAG, op["voltage_ceiling_V"])
            _verify_opc_values(runner, ((BKK_VOLTAGE_SET_TAG, op["voltage_ceiling_V"]),), "voltage ceiling")
        _required_write(runner, BKK_CURRENT_SET_TAG, current_readback)
        print(f"Current command written; waiting {op['bkk_current_settle_s']:g} s before checking and enabling power.")
        time.sleep(op["bkk_current_settle_s"])
        _verify_cell_route(runner, op["cell_port"])
        _verify_bkk_channel(runner, op["bkk_channel"])
        _verify_opc_values(runner, POWER_OFF_TAGS + VALVE_ELECTROLYSIS_TAGS + UVVIS_WASTE_TAGS
                           + ((BKK_CURRENT_SET_TAG, current_readback),),
                           "power OFF, reaction route and current setpoint before power ON")


        # ====================================================
        # 10. POWER ON
        # ====================================================

        print(
            "Turning power supply ON..."
        )

        runner.turn_on_power_supply()


        # ====================================================
        # 11. WAIT FOR ELECTROCHEMICAL RESPONSE
        # ====================================================

        print(
            f"Waiting "
            f"{op['measurement_ready_time_s']:.1f} s "
            f"with the outlet directed to waste before the UV/Vis branch flush..."
        )

        time.sleep(
            op["measurement_ready_time_s"]
        )

        _verify_current_output(runner, op)
        _flush_uvvis_path(runner, op)
        _verify_current_output(runner, op)


        # ====================================================
        # 12. LOG SUCCESSFUL PREPARATION
        # ====================================================

        _log_operating_point(
            op,
            status="ready_for_measurement"
        )

        return op


    except Exception as exc:

        _invalidate_spm_contents(runner)
        print(
            f"ERROR during hardware preparation: {exc}"
        )

        try:
            _log_operating_point(op, status="hardware_error", error_message=str(exc))
        except Exception as log_error:
            print(f"Could not log preparation error: {log_error}")

        emergency_shutdown(
            runner
        )

        raise


# ============================================================
# NORMAL SHUTDOWN / END OF EXPERIMENT
# ============================================================

def stop_pumps(runner, parameters):
    """Attempt every stop; automatic cleaning requires verified shutdown."""
    if runner.simulation_mode not in ("off", "hybrid"):
        return
    runner._mb_feed_shutdown_confirmed = False
    errors = []
    for action in (
        lambda: _set_uvvis_route(runner, "waste"),
        lambda: _ensure_power_off(runner),
        lambda: _stop_spm_delivery(runner),
        lambda: _stop_reagent_feeds(runner),
        lambda: _stop_cleaning_pump(runner),
    ):
        try:
            action()
        except Exception as exc:
            errors.append(exc)
            print(f"Warning: shutdown could not be verified: {exc}")
    if errors:
        raise RuntimeError("Feed shutdown is uncertain; automatic cleaning is blocked: "
                           + "; ".join(map(str, errors))) from errors[0]
    runner._mb_feed_shutdown_confirmed = True
    print("Power supply and pumps stopped; remaining SPM electrolyte retained.")


# ============================================================
# AUTOSAMPLER / DOWNSTREAM FLOW INFORMATION
# ============================================================

def autosampler_flow_rate(
    runner,
    parameters
):
    """
    Reaction flow reaching downstream analytical system.

    Pump 3 analytical dilution is intentionally NOT included.
    """

    op = _compute_operating_point(
        parameters
    )

    return float(
        op["total_flow_ml_min"]
    )


# ============================================================
# CLEANUP
# ============================================================

def _cleaning_settings(runner):
    config = getattr(runner, "adapter_config", {}) or {}
    _delay_setting(runner, "cleaning_pump_stop_settle_s", CLEANING_PUMP_STOP_SETTLE_S)

    def positive(value, description):
        try:
            number = float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{description} must be finite and positive.") from exc
        if isinstance(value, bool) or not math.isfinite(number) or number <= 0:
            raise ValueError(f"{description} must be finite and positive.")
        return number

    stages = []
    for key, label, tag, mode, default_duration in (
        ("water_pre", "Water before ethanol", PUMP_WATER_TAG, "electrolysis", CLEANING_WATER_PRE_DURATION_S),
        ("ethanol", "Ethanol", PUMP_CLEANING_TAG, "cleaning", CLEANING_ETHANOL_DURATION_S),
        ("water_post", "Final water", PUMP_WATER_TAG, "electrolysis", CLEANING_WATER_POST_DURATION_S),
    ):
        flow = positive(config.get(f"cleaning_{key}_flow_ml_min", config.get(
            "cleaning_flow_ml_min", CLEANING_FLOW_ML_MIN)), "Cleaning flow (mL/min)")
        # Preserve explicit older Pump 6 duration overrides for its ethanol step.
        fallback_duration = config.get("cleaning_duration_s", default_duration) if key == "ethanol" else default_duration
        duration = positive(config.get(f"cleaning_{key}_duration_s", fallback_duration), "Cleaning duration (s)")
        command = round(flow * (1000.0 if tag == PUMP_WATER_TAG else 1.0), 4)
        if not math.isfinite(command) or command <= 0:
            raise ValueError("Cleaning flow cannot be represented by the pump command.")
        stages.append({"label": label, "tag": tag, "mode": mode,
                       "flow_ml_min": flow, "command": command, "duration_s": duration})
    # cleaning_water_port is ignored; ROT_VALVE always selects the cell inlet.
    return stages


def _stop_cleaning_flows(runner):
    """Attempt both stops; neither valve may move while either pump is uncertain."""
    errors = []
    for tag, name in ((PUMP_WATER_TAG, "Pump 2 water"), (PUMP_CLEANING_TAG, "Pump 6 ethanol")):
        try:
            _required_write(runner, tag, 0)
            _verify_opc_values(runner, ((tag, 0),), f"{name} stopped")
        except Exception as exc:
            errors.append(exc)
            print(f"Warning: {name} stop could not be verified: {exc}")
    runner._mb_cleaning_active = bool(errors)
    if errors:
        raise RuntimeError("Cleaning-pump shutdown is uncertain: " + "; ".join(map(str, errors))) from errors[0]
    _settle_after_ethanol_stop(runner)


def _verify_cleaning_idle(runner, cell_port):
    _verify_opc_values(runner, POWER_OFF_TAGS + FEED_STOP_TAGS + ((PUMP_CLEANING_TAG, 0),),
                       "power and pumps stopped before cleaning valve change")
    runner.spm.get_syringe_state()
    _verify_cell_route(runner, cell_port)


def cleanup(runner, parameters):
    """Rinse the selected cell and UV/Vis path with water, ethanol, then water.

    Called after feed shutdown. Failed experiments or unverified shutdowns
    never start cleaning flows. Pump 2 supplies water through V_02=0 and
    Pump 6 supplies ethanol through V_02=1. V_01=1 sends all three rinses
    through UV/Vis. Pumps stop before switching V_02; both cell selectors
    stay on the selected cell. The separate SPM contents are retained.
    """
    if runner.simulation_mode not in ("off", "hybrid"):
        print("Full simulation mode: skipping water/ethanol/water cleaning.")
        return
    if not getattr(runner, "_experiment_completed", True):
        print("Experiment failed: skipping automatic cleaning; shutdown only.")
        return
    if not getattr(runner, "_mb_feed_shutdown_confirmed", False):
        print("Feed shutdown is unverified: skipping automatic cleaning.")
        return

    stages = _cleaning_settings(runner)
    cell_name = str((parameters or {}).get("cell", ""))
    if cell_name not in CELL_METADATA:
        raise ValueError("Cleaning requires the selected cell (EC1, EC2 or EC3).")
    cell_port = int(CELL_METADATA[cell_name]["cell_port"])
    error = None
    cleaning_stopped = False
    try:
        _ensure_power_off(runner)
        _stop_cleaning_flows(runner)
        for index, stage in enumerate(stages, 1):
            _verify_cleaning_idle(runner, cell_port)
            _set_flow_mode(runner, stage["mode"])
            _set_uvvis_route(runner, "uvvis")
            print(f"Cleaning {index}/{len(stages)}: {stage['label']}, "
                  f"{stage['flow_ml_min']:g} mL/min for {stage['duration_s']:g} s "
                  f"({stage['flow_ml_min'] * stage['duration_s'] / 60.0:g} mL); "
                  f"cell port {cell_port}, outlet through UV/Vis.")
            # Mark motion uncertain before starting; a lost reply can leave a pump running.
            runner._mb_cleaning_active = True
            runner._mb_feed_shutdown_confirmed = False
            if stage["tag"] == PUMP_CLEANING_TAG:
                # Set before the write: a lost start reply may leave Pump 6 on.
                runner._mb_ethanol_needs_settle = True
            _required_write(runner, stage["tag"], stage["command"])
            _verify_opc_values(runner, ((stage["tag"], stage["command"]),), "cleaning flow command")
            time.sleep(stage["duration_s"])
            _stop_cleaning_flows(runner)
            _verify_cell_route(runner, cell_port)
            commands = VALVE_ELECTROLYSIS_TAGS if stage["mode"] == "electrolysis" else VALVE_CLEANING_TAGS
            _verify_opc_values(runner, commands + UVVIS_MEASUREMENT_TAGS, "cleaning route commands")
    except BaseException as exc:
        error = exc
    finally:
        try:
            _stop_cleaning_flows(runner)
            _verify_cleaning_idle(runner, cell_port)
            cleaning_stopped = True
        except Exception as exc:
            if error is None:
                error = exc
            else:
                print(f"Cleaning shutdown or idle verification also failed: {exc}")
        # Never move either switching valve if a cleaning pump may still be flowing.
        if cleaning_stopped:
            for restore in (lambda: _set_uvvis_route(runner, "waste"),
                            lambda: _set_flow_mode(runner, "electrolysis"),
                            lambda: _verify_cell_route(runner, cell_port)):
                try:
                    restore()
                except Exception as exc:
                    if error is None:
                        error = exc
                    else:
                        print(f"Restoring the stopped route also failed: {exc}")
    if error is not None:
        runner._mb_feed_shutdown_confirmed = False
        raise error
    runner._mb_feed_shutdown_confirmed = True
    print("Water/ethanol/water cleaning complete; pumps stopped, electrolysis mode and waste route restored.")


def cleaning_electrochemical_cell(runner):
    """Use the same MB water/ethanol/water sequence for maintenance cleaning."""
    if runner.simulation_mode not in ("off", "hybrid"):
        return
    if getattr(runner, "closed", False):
        raise RuntimeError("The MB runner is disconnected; reconnect before cleaning.")
    if not getattr(runner, "_experiment_completed", False):
        raise RuntimeError("Additional MB cleaning requires a successfully completed experiment.")
    port = getattr(runner, "_mb_selected_cell_port", None)
    cell = next((name for name, info in CELL_METADATA.items() if info["cell_port"] == port), None)
    if cell is None:
        raise RuntimeError("No verified MB cell route is available for additional cleaning.")
    parameters = {"cell": cell}
    stop_pumps(runner, parameters)
    cleanup(runner, parameters)


def protocol_info():
    return {
        "title": "MB - current density, reactor flow and integrated UV/Vis area",
        "description": "Five inputs; fixed Na2SO4 on SPM port 2. Integrate 500-760 nm using an area calibration. Applied charge is calculated and logged. Set the current cap in the sidebar.",
        "documentation": "docs/MB_Current_Density_Flow_Protocol.md",
    }


def _require_area_mode(runner):
    if runner.simulation_mode != "off":
        return
    config = getattr(runner, "uvvis_config", {}) or {}
    if runner.measurement_backend != "uvvis" or config.get("signal_mode") != "integrated_area":
        raise ValueError("MB_current_density_flow requires integrated-area UV/Vis measurements.")
    if config.get("wavelength_min_nm") != 500.0 or config.get("wavelength_max_nm") != 760.0:
        raise ValueError("MB_current_density_flow requires the 500-760 nm integration range.")


def _current_settings(runner):
    config = getattr(runner, "adapter_config", {}) or {}
    limit = _positive_number(config.get("mb_max_current_a", BKK_DEFAULT_MAX_CURRENT_A), "Maximum total current (A)")
    if limit > 8.0:
        raise ValueError("Maximum total current cannot exceed the instrument's 8 A rating.")
    voltage = config.get("mb_voltage_ceiling_v")
    if voltage is not None:
        voltage = _positive_number(voltage, "Voltage ceiling (V)")
        if not 0.001 <= voltage <= BKK_MAX_VOLTAGE_V:
            raise ValueError("Voltage ceiling must be between 0.001 and 32 V.")
        voltage = round(voltage, 3)
    charge_limit = config.get("mb_max_charge_f_mol")
    if charge_limit is not None:
        charge_limit = _positive_number(charge_limit, "Maximum applied charge (F/mol)")
    return {
        "max_current_A": limit, "voltage_ceiling_V": voltage, "max_charge_F_mol": charge_limit,
        "current_abs_tolerance_A": _positive_number(config.get("mb_current_abs_tolerance_a", BKK_CURRENT_ABS_TOLERANCE_A), "Current tolerance (A)"),
        "current_rel_tolerance": _positive_number(config.get("mb_current_rel_tolerance", BKK_CURRENT_REL_TOLERANCE), "Relative current tolerance"),
    }


def _validate_limits(op, settings):
    if max(op["total_current_A"], op["current_command_A"]) > settings["max_current_A"] + 1e-12:
        raise ValueError("Requested current density exceeds the maximum total current for the selected cell area.")
    commanded_charge = op["applied_charge_F_mol"] * op["current_command_A"] / op["total_current_A"]
    if settings["max_charge_F_mol"] is not None and max(op["applied_charge_F_mol"], commanded_charge) > settings["max_charge_F_mol"]:
        raise ValueError("Requested operating point exceeds the maximum applied charge.")


def _derived_current_fields(snapshot, op, settings):
    command = op["current_command_A"]
    tolerance = max(settings["current_abs_tolerance_A"], settings["current_rel_tolerance"] * command)
    fields = {
        "Electrical Control Mode": "Current density / reactor flow",
        "Electrolyte": FIXED_ELECTROLYTE,
        "Requested Current Density (mA/cm2)": op["current_density_mA_cm2"],
        "Requested Current (A)": op["total_current_A"], "Commanded Current (A)": command,
        "Maximum Total Current (A)": settings["max_current_A"],
        "Voltage Ceiling Override (V)": settings["voltage_ceiling_V"],
        "Reactor Flow (mL/min)": op["total_flow_ml_min"], "Electrode Area (cm2)": op["electrode_area_cm2"],
        "Residence Time (s)": op["residence_time_cell_s"],
        "Nominal Applied Charge (F/mol)": op["applied_charge_F_mol"],
        "Measured Current Density (mA/cm2)": None, "Estimated Applied Charge (F/mol)": None,
        "Current Tracking Tolerance (A)": tolerance,
        "Charge Dose Basis": "Measured current / nominal inlet MB molar flow; Pump 3 excluded; steady-state estimate",
    }
    def finite(value):
        return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
    current, voltage = snapshot.get("BKK Read Current (A)"), snapshot.get("BKK Read Voltage (V)")
    current_set, voltage_set = snapshot.get("BKK Set Current (A)"), snapshot.get("BKK Set Voltage (V)")
    errors = []
    current_ok = finite(current) and current > 0 and abs(current - command) <= tolerance
    fields["Current Tracking Accepted"] = current_ok
    if not current_ok:
        errors.append("Output current unavailable or outside tolerance; check voltage compliance and remote control")
    if finite(current) and current >= 0:
        fields["Measured Current Density (mA/cm2)"] = current * 1000 / op["electrode_area_cm2"]
        fields["Estimated Applied Charge (F/mol)"] = current * 60 * 1e6 / (FARADAY_CONSTANT * op["mb_target_mM"] * op["total_flow_ml_min"])
        if current > settings["max_current_A"] + settings["current_abs_tolerance_A"]:
            errors.append("Measured current exceeds configured total-current cap")
        if settings["max_charge_F_mol"] is not None and fields["Estimated Applied Charge (F/mol)"] > settings["max_charge_F_mol"]:
            errors.append("Measured-current charge estimate exceeds configured cap")
    if not finite(current_set) or not math.isclose(current_set, command, rel_tol=0, abs_tol=1e-6):
        errors.append("Current setpoint does not match the requested command")
    if not finite(voltage_set) or not 0 < voltage_set <= BKK_MAX_VOLTAGE_V:
        errors.append("Voltage ceiling readback is unavailable or invalid")
    elif settings["voltage_ceiling_V"] is not None and not math.isclose(voltage_set, settings["voltage_ceiling_V"], rel_tol=0, abs_tol=1e-6):
        errors.append("Voltage ceiling does not match the configured override")
    if not finite(voltage) or voltage < 0 or voltage > BKK_MAX_VOLTAGE_V:
        errors.append("Output voltage readback is unavailable or invalid")
    fields["Electrical Accepted"] = not errors
    fields["Electrical Status"] = "; ".join(errors) if errors else "ok"
    return fields


def uvvis_acquisition_metadata(runner, parameters):
    if runner.simulation_mode != "off":
        return {}
    snapshot = _read_bkk_snapshot(runner)
    snapshot.update(_derived_current_fields(snapshot, _compute_operating_point(parameters), _current_settings(runner)))
    return snapshot


def _verify_current_output(runner, op):
    if runner.simulation_mode not in ("off", "hybrid"):
        return
    for attempt in range(OPC_CHECK_ATTEMPTS):
        fields = _derived_current_fields(_read_bkk_snapshot(runner), op, op)
        if fields["Electrical Accepted"]:
            return
        if attempt + 1 < OPC_CHECK_ATTEMPTS:
            time.sleep(OPC_CHECK_INTERVAL_S)
    raise RuntimeError("Current-controlled MB preparation failed: " + fields["Electrical Status"])


def calculate_real_result(runner, mean_measurement, parameters, objectives, directions):
    if runner.simulation_mode == "off":
        op, settings = _compute_operating_point(parameters), _current_settings(runner)
        provider = runner._get_uvvis_measurement()
        count = int(provider.config["n_replicates"])
        snapshots = [item.get("metadata", {}) for item in provider.reader.acquisitions[-count:]]
        derived = [_derived_current_fields(item, op, settings) for item in snapshots]
        complete = len(snapshots) == count and all(item["Electrical Accepted"] for item in derived)
        fields = _derived_current_fields({}, op, settings)
        for key in ("Measured Current Density (mA/cm2)", "Estimated Applied Charge (F/mol)", "Measured Current (A)", "Measured Voltage (V)"):
            fields[key] = None
        fields.update({"Electrical Accepted": complete, "Current Tracking Accepted": complete,
                       "Electrical Snapshot Count": len(snapshots),
                       "Electrical Summary Basis": "Arithmetic mean of snapshots for the final UV/Vis stability window",
                       "Electrical Status": "ok" if complete else "Missing or invalid final-window electrical readbacks"})
        if complete:
            fields["Measured Current (A)"] = math.fsum(item["BKK Read Current (A)"] for item in snapshots) / count
            fields["Measured Voltage (V)"] = math.fsum(item["BKK Read Voltage (V)"] for item in snapshots) / count
            for key in ("Measured Current Density (mA/cm2)", "Estimated Applied Charge (F/mol)"):
                fields[key] = math.fsum(item[key] for item in derived) / count
        runner.last_protocol_result_fields = fields
        _log_operating_point(op, "measured" if complete else "electrical_rejected", electrical=fields)
        if not complete:
            raise RuntimeError("MB current/flow electrical validation failed; result excluded from optimization.")
    return runner.process_adapter.calculate_real_result(runner, mean_measurement, parameters, objectives, directions)
