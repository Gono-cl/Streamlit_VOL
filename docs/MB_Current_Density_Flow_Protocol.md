# MB protocol: current density, reactor flow and integrated UV/Vis area

Select `MB_current_density_flow.py` in a **new campaign**. This protocol was added on 8 December 2026. Its five optimization inputs are:

| Parameter name | Unit/type | Meaning |
| --- | --- | --- |
| `current_density` | mA/cm2 | Requested geometric current density |
| `flow_rate` | mL/min | Total liquid feed through the electrochemical cell |
| `substrate_concentration` | mg/L | MB concentration after mixing, at the cell inlet |
| `electrolyte_concentration` | mol/L | Na2SO4 concentration after mixing |
| `cell` | categorical | `EC1`, `EC2`, `EC3` |

Na2SO4 is fixed, using SPM source port 2 and the existing 0.4 M stock setting. There is no electrolyte-type optimization variable. The older `MB_6_variables.py` and `MB_voltage_flow.py` remain available. Campaigns using their variables must retain their original protocols; a new campaign is needed for this parameterization.

## Current, flow and calculated charge

The protocol calculates current as `I_A = current_density_mA_cm2 * area_cm2 / 1000`. Existing electrode areas are EC1 4.74, EC2 6.31 and EC3 4.85 cm2. The current command follows the existing OPC write rounding to four decimal places in A; requested and commanded values are recorded separately.

Applied charge is derived, rather than supplied as an optimization input:

`q_F_per_mol = I_A / (96485.33212 * inlet_MB_molar_flow_mol_per_s)`

MB molecular weight is 319.85 g/mol for the anhydrous reagent. Both the nominal charge based on requested current and the estimate based on measured current are logged. These are steady-state charge-per-inlet-mole estimates, not time-integrated coulometry or Faradaic efficiency measurements.

Pump 1 supplies the configured 400 mg/L MB stock, Pump 2 supplies water and the SPM supplies electrolyte. Their flows sum to `flow_rate`. Pump 3 adds water downstream and is excluded from reactor flow, residence time, formulation and applied charge. Existing minimum reactor flow (0.45 mL/min), minimum SPM flow (50 uL/min), stock concentration and nonnegative-water-flow checks remain in force.

The sidebar exposes:

- **Maximum total current:** initially 0.200 A. The same current density produces different currents in different cells. Choose bounds that remain feasible for every selected cell; the 8 A widget maximum is the instrument rating, not a validated setup limit.
- **Voltage ceiling override:** optional. Blank retains the power supply's existing voltage ceiling. Entering a value writes and verifies that ceiling while power is OFF. This is constant-current operation; voltage is not a campaign variable.
- **Maximum applied charge:** optional. When supplied, both nominal and command-rounded charge are checked before preparation; measured-current estimates are also checked during acquisition. Blank adds no charge cap.

The selected inlet/outlet ports and exclusive BKK channel are established before feeds start. The current setpoint is written with power OFF, followed by the existing 3 s delay. After electrochemical stabilization to waste, actual current is checked before and after the UV/Vis branch flush. Initial tracking tolerance is the larger of 1 mA and 5% of the current command; adapter configuration keys `mb_current_abs_tolerance_a` and `mb_current_rel_tolerance` can adjust it. Zero, missing or mismatched output current cannot produce an accepted electrical result. This checks current tracking, not a dedicated instrument CC-mode status bit.

For the planned 100-200 mg/L MB, 0.05-0.20 M electrolyte and 0.5-1.0 mL/min reactor-flow bounds, a 400 mg/L MB stock remains feasible. At 200 mg/L MB and 0.20 M electrolyte (0.4 M stock), Pump 1 and SPM each supply half the reactor flow, leaving Pump 2 at zero. Stock concentration changes feed proportions; nominal charge depends on the final inlet concentration and reactor flow, so its previously calculated range is unchanged. This stock setting applies to this new protocol.

## Integrated optical signal: 500-760 nm

Choose **UV/VIS (Spectragryph CSV)** and **Integrated spectral area** in the measurement settings, with lower wavelength 500 nm, upper wavelength 760 nm and concentration unit **mg/L**. Real runs of this protocol require those settings.

The response for each fresh spectrum is the signed integral of exported absorbance between 500 and 760 nm, using the trapezoidal rule. Its unit is **AU*nm** (AU·nm). It is not a maximum, average absorbance or sum of unweighted detector bins. Boundary absorbances are linearly interpolated if the export does not contain exactly 500 or 760 nm. Ascending and descending wavelength grids are supported. Missing coverage, duplicate/nonmonotonic wavelengths, empty or non-finite spectra are rejected. There is no additional software baseline subtraction, smoothing or clipping of negative absorbance. Use the same instrument blank/reference procedure for standards and samples.

The area is converted to concentration using `C = (area - intercept) / slope`. A single-wavelength calibration, including the 600 nm model, cannot be used for this calculation. Mode, exact integration bounds, method, baseline processing and units must match the saved area calibration. The existing model hash also prevents a changed calibration from silently being used to resume a campaign.

The existing rolling window uses the integrated areas for CV, SD and timestamp-based drift checks. CV remains in %. **Area SD and drift limits must be established in AU*nm.** Their UI fields start empty and are saved separately from the peak limits in AU. An enabled drift check requires an area drift limit; SD/automatic mode also requires an area SD limit. No conversion of the old 0.010 AU drift setting is assumed. The latest consecutive spectra must satisfy the chosen dispersion criterion and the enabled drift criterion.

Automatic downstream dilution uses a **20 s minimum settling wait after setting Pump 3 flow, before collecting fresh spectra**, with the existing flow limit and range-based retries. Older saved 10 s settings are raised to 20 s when the campaign is resumed; longer saved or adapter-configured waits are retained. The shared wait also applies before the initial undiluted measurement and after Pump 3 is stopped if dilution was used. This is separate from the volume-based UV/Vis branch flush. The default/minimum is `ANALYTICAL_DILUTION_WAIT_S = 20.0`; an adapter override uses `uvvis_dilution_wait_s`.

The concentration from the area calibration is multiplied by `1 + Pump3_flow / reactor_flow`. Failed optical/electrical windows and unresolved out-of-range readings are excluded from optimization. Integration does not correct detector saturation; validate the optical range and dilution behavior experimentally. Broad-band absorption can include products and matrix effects, so assess recovery in the actual electrolyte and after dilution before interpreting concentration-derived apparent MB removal.

## Build the area calibration from saved standards

The offline helper `InlineAnalytics/build_area_calibration.py` reads actual saved standard spectra using the same integration code. It never commands pumps or power. Create a comma-separated manifest with these column names; paths can be relative to the manifest:

```csv
concentration_mg_L,spectrum_file
0,standards/blank_001.csv
5,standards/5mgL_001.csv
20,standards/20mgL_001.csv
50,standards/50mgL_001.csv
```

These are example filenames, not supplied measurement data. Use your actual standards, including repeat exports as separate rows. A spectrum cannot be listed twice as an independent replicate. The helper requires at least three distinct concentration levels and fits a free intercept with equal weight per concentration-level mean. It records individual areas, file hashes, level means, residuals, fit coefficients and the concentration range. It reports a fit; it does not establish analytical validation or quantification limits.

From the Streamlit_VOL folder, in the project's Python environment:

```powershell
python -m InlineAnalytics.build_area_calibration .\standards.csv --output .\InlineAnalytics\MB_area_500_760.json
```

The output filename must be new; existing calibration files are not overwritten. Inspect residuals and independently prepared check-standard recovery, low-level response, electrolyte effects, dilution recovery and stability before using the model. Select the resulting JSON in the UI and establish the area QC limits. No calibration coefficients or limits have been invented as part of this software change.

## Execution and data

Existing SPM startup homing to waste, same-electrolyte top-up, matching cell routing, waste-first stabilization, analytical branch flushing and automatic dilution are retained.

Between successful experiments, this protocol performs **one water-only rinse using Pump 2 at 2 mL/min for 180 s (6 mL)**. Water passes through the selected cell, downstream bubble trap and UV/Vis flow cell with the power supply OFF. V_02 remains in the reaction/water route (0); V_01 selects UV/Vis (1) during rinsing. Both cell selectors remain on the selected cell. Pump 6 remains stopped throughout; no ethanol stage is performed. Once rinsing ends, pumps are stopped and verified before the outlet returns to waste. Maintenance cleaning uses the same water-only rinse.

Defaults are `CLEANING_FLOW_ML_MIN = 2.0` and `CLEANING_WATER_DURATION_S = 180.0` in the protocol. Optional adapter keys `cleaning_water_flow_ml_min` and `cleaning_water_duration_s` override this rinse's flow and duration. Older generic and water/ethanol/water stage settings are ignored by this protocol, so loading a saved campaign cannot restore ethanol cleaning or its old timings. Pump 6 stop/readback interlocks are retained. Failed experiments and uncertain shutdowns still block automatic cleaning flows.

Raw measurement CSVs contain the integrated area, area SD, CV, drift statistics and limits with appropriate AU*nm labels; integration limits and processing metadata; concentration and dilution correction; spectrum filename and timestamps; calibration model/hash; and all four BKK set/read voltage/current values. Each optical acquisition also includes measured current density and a charge estimate. Campaign exports include the final optical-window summary and electrical summary. Missing electrical values remain missing and cause final electrical validation to fail; nominal current is not substituted for a missing reading. `Accepted` in a raw optical attempt describes the optical window; `Electrical Accepted` separately records electrical validity.

An additional `MB_current_density_flow_experiment_log.csv` records prepared conditions and the final measured electrical summary. Columns include units. Full/hybrid simulated analytical results do not manufacture measured electrical summaries. Saved campaign setups include signal mode, range, calibration selection, separate area QC limits and the protocol's current/voltage/charge settings, even before the first experiment.

Software validation uses synthetic spectral exports and mocked USB/OPC hardware. The new protocol and area calibration still require verification on the lab installation before an unattended campaign.
