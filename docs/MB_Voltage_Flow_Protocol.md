# MB protocol: voltage and reactor flow

Protocol file: `running_protocols/MB_voltage_flow.py` (2026-11-26).

This is a separate copy of `MB_6_variables.py`. It controls whole-cell voltage
and reactor flow directly. The existing current-density/applied-charge protocol
remains available for its original campaigns.

## Campaign inputs

Select **MB_voltage_flow.py** in **Running Protocol File**. Create a new campaign
with these six variables using the existing variable selector:

| UI variable | Internal key | Type / unit |
| --- | --- | --- |
| Voltage | `Voltage` | Continuous, V |
| Flow Rate | `flow_rate` | Continuous, mL/min |
| Substrate Concentration | `substrate_concentration` | Continuous, mg/L |
| Electrolyte Concentration | `electrolyte_concentration` | Continuous, mol/L |
| Cell | `cell` | Categorical, chosen from EC1, EC2, EC3 |
| Electrolyte | `electrolyte` | Categorical, chosen from Na2SO4, NaCl, NaNO3 |

Use the subset of categories appropriate for the campaign. Do not add current
density or applied charge as optimization inputs to this variant. These are
measured-current-derived outputs. Voltage is the two-electrode cell voltage,
not an anode potential versus a reference electrode.

The sidebar **MB current ceiling (A)** defaults to **0.200 A (200 mA)**, following
the previous current trial. It is saved in the campaign setup, run metadata and
resume configuration as `process_adapter_config.bkk_current_limit_a`. Set it
before starting. Its 8 A UI maximum is the BKK 9140 instrument rating, not a
validated operating limit for the reactor. It uses 1 mA increments.

Use the calibration validated for the installed optical path. Selecting this
protocol does not change any calibration file or UV/Vis settings.

## Formulation and timing

Reactor flow is the sum of Pump 1 MB stock, Pump 2 water and SPM electrolyte.
Pump 3 analytical dilution is downstream and is excluded from reactor flow,
residence time and charge-dose calculations.

The copied protocol retains the source's stock concentrations, electrode areas,
cell volumes, minimum reaction flow (0.45 mL/min), minimum SPM flow (50 uL/min),
nonnegative-water constraint and dead-volume-based waits. Reagent pump commands
retain the source's rounding to whole uL/min; recorded reactor flow is nominal,
not an independently measured flow.

At a requested reactor flow Q:

- MB stock flow = Q * inlet MB concentration / MB stock concentration.
- Electrolyte stock flow = Q * inlet electrolyte concentration / electrolyte stock concentration.
- Water flow = Q minus the two stock flows.

No current is assumed when computing these flows.

## Electrical sequence

1. Turn output and feeds off and establish the waste route.
2. Initialize the SPM as needed, select matching inlet/outlet cell ports, and
   select exactly one BKK channel with output off. Retain the 1 s channel-switch hold.
3. Load/top up electrolyte, start the feeds and perform the upstream/cell flush.
4. Recheck routing/channel exclusivity. Write the current ceiling to
   `Hitec_OPC_DA20_Server-%3EE_CHEM%3ABKK_P.SETCURR`, and write the voltage to
   `Hitec_OPC_DA20_Server-%3EE_CHEM%3ABKK_P.SETVOLT`.
5. Wait 3 s, then verify both command values, output-off commands and routing.
6. Enable output and wait for electrochemical stabilization and downstream transport to waste.
7. Check delivered voltage/current, switch to UV/Vis, flush its branch and check
   delivered voltage/current again before acquisition.

Voltage is positive, limited to 32 V and written to 1 mV precision. Voltage
tracking is checked against the requested voltage with tolerance
`max(0.1 V, 2% of requested voltage)`. These commissioning tolerances can be
configured with `bkk_voltage_abs_tolerance_v` and `bkk_voltage_rel_tolerance`.
The pre-enable hold is configurable as `bkk_voltage_settle_s` (positive seconds).

The BKK 9140 automatically enters current control if the load requires more
than the ceiling. The protocol does not raise that ceiling automatically. A
voltage mismatch, invalid electrical readback, changed setpoint or measured
current exceeding the ceiling by more than the 5 mA readback allowance blocks
acceptance. The existing shutdown/connection cleanup runs on failure.
These are OPC readback checks, not an independent CV-mode or relay-contact sensor.

## Electrical data and charge dose

Every fresh UV/Vis spectrum receives the existing four readbacks with the full
`Hitec_OPC_DA20_Server->E_CHEM:` prefix:

- `BKK_P.SETVOLT` and `BKK_P.VOLT`, in V.
- `BKK_P.SETCURR` (the current ceiling) and `BKK_P.CURR` (measured current), in A.

Additional raw columns include electrode area, nominal reactor flow, requested
voltage, current ceiling, electrical acceptance/status and:

- **Measured Current Density (mA/cm2)** = measured current [A] * 1000 / area [cm2].
- **Estimated Applied Charge (F/mol)** = measured current [A] /
  (96485.33212 [C/mol] * inlet MB molar flow [mol/s]).

Inlet molar flow uses nominal inlet MB concentration, anhydrous molecular weight
319.85 g/mol and reactor flow. Charge dose uses all supplied current, without
assuming a Faradaic efficiency. It is a steady-state charge-per-inlet-mole
estimate from a current snapshot, not integrated charge over the whole run.
Electrical reads occur sequentially after reading a spectrum; their UTC start
and end times are retained, separately from the spectrum time.

Raw spectra and rejected dilution/stability attempts retain their individual
readbacks. Missing current stays blank and does not become zero or the current
ceiling. A genuine measured zero gives zero derived current density and dose.

Campaign result rows and CSV/Excel exports additionally contain the arithmetic
mean current, voltage, current density and charge dose from the **final UV/Vis
stability window of the final accepted dilution attempt**. Earlier attempts and
readings outside that window do not enter the summary. All required electrical
snapshots in that window must be valid; otherwise the experiment fails and does
not update the optimizer. Optical acceptance columns describe optical checks;
electrical acceptance/status are separate columns.

For the OPC measurement backend, the result summary uses one explicitly labelled
electrical snapshot after measurement collection; it is not a per-spectrum log.
Hybrid/full simulation does not fabricate measured electrical values.

Files:

- Per-spectrum data: the existing `raw_measurements/<campaign>_uvvis_measurements.csv`.
- Campaign summaries: existing checkpoints and campaign CSV/Excel exports.
- Separate operating-point/result log: `MB_voltage_flow_experiment_log.csv`.

All new physical quantities have units in their column titles. Preparation rows
leave measured current density and dose empty until a real readback is available.

## Retained hardware routines

The new copy retains inlet/outlet rotary routing, exclusive early electrical
cell selection, waste diversion during startup, UV/Vis flushing, SPM homing and
same-electrolyte top-up/changeover rinses. It retains the source's water/ethanol/
water cleaning sequence and 5 s hold after stopping Pump 6. UV/Vis calibration,
automatic dilution, CV/SD checks, drift checks and degradation calculation remain
the existing software workflows.

Start a fresh campaign for the new voltage/flow input definition. Saved campaigns
using current density and applied charge should continue with `MB_6_variables.py`.

Instrument reference: [BKK 9140 series manual, automatic CV/CC switching and ratings](https://bkpmedia.s3.us-west-1.amazonaws.com/downloads/manuals/en-us/9140_Series_manual.pdf).
