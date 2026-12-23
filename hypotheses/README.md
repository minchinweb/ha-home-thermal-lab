# Hypotheses

Each file states one claim, the data needed, the method, and a result log.
Status values: `untested`, `in progress`, `supported`, `refuted`, `revised`.

The experiments are meant to be run by the `home_thermal_lab` custom
component (`custom_components/home_thermal_lab/`), using data already in
Home Assistant, so they can be re-run later or by others.

| # | Hypothesis | Stage | Status |
|---|---|---|---|
| [01](01-sine-wave.md) | Daily temperature is roughly sinusoidal | A. Validate the wave | in progress: fits within about 1 C; more locations being added |
| [02](02-solar-noon-peak.md) | Peak at solar noon, trough at solar midnight | A | in progress: the peak comes 1-3 h after solar noon |
| [03](03-ground-temperature.md) | Ground temperature follows a damped, lagged wave of air temperature | B. Characterise house | first run: fits the 1.8 m soil roughly (RMSE 1.5 C with an offset) |
| [04](04-envelope-flux.md) | Heat flux through the envelope from inside and outside (or ground) temperatures | B | untested on its own (envelope terms are in 13, 16 and 17) |
| [05](05-furnace-power.md) | Furnace heating power from room gradient | B. Characterise house | in progress: stages, call lengths and rise measured; call statistics sensor; first Z3 calls: the master is the slowest room of its zone |
| [06](06-crossover-bleed.md) | Heat crosses over between zones during a call (strongest into the kitchen) | B | in progress: register airflow measured; the kitchen gets 68-88% of its own flow whichever zone calls, so it is in practice unzoned; on 3 Nov bleed was about 80% of the kitchen overheating, and opening its windows removed about 300 W/K; almost no bleed into the basement (Z2 thermostat +0.2 to 0.3 C/h on other calls) |
| [07](07-ac-power.md) | AC cooling power from room gradient | B | waiting for the cooling season |
| [08](08-fan-flux.md) | Heat flux of running the furnace fan | B | supported for the basement: over 8 no-fan nights (ended 16 Nov) the basement bedrooms cooled about 30% faster without the fan, other floors unchanged; a room mixes faster when its own zone is supplied (supply is per zone); fan-only draw under about 50 W; the zone model has a per-zone supply term |
| [09](09-door-state.md) | Door open/closed from inter-room gradients | B | two runs: too few clean door edges |
| [10](10-static-flux.md) | Static heat flux between rooms/floors | B | testing: 8 no-fan nights: the basement-to-main coupling is mostly z2's fan supply, upstairs and main floor static; 618 still bins ready for the pairwise fit |
| [11](11-solar-gain.md) | Predict room solar gain | C. Disturbances | horizon fits checked against window photos and sizes; with the other zones' calls as terms the windows add little (3% in the kitchen); apertures a tenth to a half of the glass; the house shades the kitchen's east window from late September to mid-March, and the kitchen's sun gain cannot be measured from autumn data |
| [12](12-wind-loss.md) | Predict heat loss from wind speed/direction | C | first run: no wind effect detectable |
| [13](13-thermal-momentum.md) | Measure the house's thermal momentum (inertia, time constant) | B | in progress: tau about 54 h; furnace lag 6-12 min, overshoot 0.2 C; a delivery lag does not help the 15 min forecast; effective room capacity 80-230 times the air; the master's long duct dips it at the start of a call and warms it after |
| [14](14-electrical-heat.md) | Electrical use becomes indoor heat | B | in progress: blower +0.2 kW when heating; small plug loads not resolvable |
| [15](15-occupancy.md) | Occupancy from room temperature changes | B | three runs: the office signal is the computer, not body heat |
| [16](16-predict-day.md) | Predict next-day house/room temperature | D. Predict and control | hybrid (profile plus the coupled zone model's departures) beats profile plus offset: 0.44 against 0.46 C over the day, 0.19 against 0.27 C over hours 0-5; live forecast uses it |
| [17](17-control.md) | Decide whether to run furnace/AC to avoid overshoot | D | shadow mode; sensors ready, not yet deployed |
| [18](18-shower-heat.md) | Showers from bathroom humidity, and their heat | C | first run: showers detected; heat into the house not measurable; the sensor reports too rarely, and the house meter is too noisy, to time the bath fan |

Findings about the house that are not hypotheses (for example, when the kitchen's east window gets sun) are in [other-findings.md](other-findings.md).

## Dependency order

A (1, 2) feeds back into the wave component. B and C produce the parameters
for a grey-box RC thermal model. D (16, 17) uses that model plus a weather
forecast, and only makes sense once B and C hold up.

## Cross-cutting notes

- Home Assistant's recorder keeps state history and 5-minute statistics for
  `purge_keep_days`: 10 days until 1 November 2026, now 60 (checked on 2
  November: nothing before 22 October was purged overnight, so the setting
  is live; the full 60 days will be there from about 21 December). Long-term
  statistics are hourly and kept indefinitely.
- Zoning valves leak into non-calling zones, so "off" is not zero flow.
  Model spillover as a fitted parameter.
- Furnace, fan, solar gain and occupants all act at once. Pick clean windows
  (e.g. overnight, one actor changing) to isolate effects.
- The zone board upstream of the thermostats means any zone's call starts the furnace or blower, but only the calling zones' dampers open (heat and AC take priority over fan calls; see 05). The returns are not zoned, so the blower draws from every floor. Treat the equipment as whole-house and the supply air as per zone (plus damper leakage, 06).
- The "Home Performance" integration publishes its own per-room heating-active flags, window-open sensors and daily estimated energy. Use it as a cross-check on our results for 05, 10 and 13; it is not an input.
- What other projects and standards suggest for each hypothesis is in the
  Summary of `docs/literature-review.md`. Hypotheses 04, 05, 09, 11, 12, 13,
  16 and 17 have a note on it. The Manual J prior art (Eldr and
  projects.manual-j, `docs/prior-art-review.md`) adds notes to 03, 04, 07,
  11 and 16. The Smart Heating Control review (literature review, section c)
  adds notes to 04, 05, 09, 11, 13, 16 and 17. Report temperature errors
  as RMSE and mean bias in °C, not as CV(RMSE) or NMBE.
- AC and oven are not individually metered, so they are unexplained terms
  in the electrical-to-heat balance (#14).

## Zone map (this house)

Which room sensors belong to which zone (from the owner, checked against the first regression, where each room responds most to its own zone's calls):

| Zone | Rooms and sensors |
|---|---|
| z1 | Kitchen (`sensor.z1_temperature`) |
| z2 | Basement (`sensor.z2_temperature`), NE and SE basement bedrooms, the S basement bedroom |
| z3 | Master bedroom (`sensor.z3_temperature`), the N bedroom, upstairs bathroom |
| z4 | Office (`sensor.z4_temperature`), the office sensor, the office air-quality sensor, the W bedroom |

The W bedroom has a thermostat (`climate.w_bedroom_thermostat`), but it is non-functional and only used as a convenient way to measure the temperature there.

