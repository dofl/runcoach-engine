# RunCoach — Adaptive Running Training Engine (Core Logic)

Pure Python core logic of an adaptive running coach (no credentials, no web auth, no personal data).

## Architecture Overview
- `models.py` — Dataclasses for `Athlete`, `Preferences`, `Activity`, `PlannedWorkout`, `WorkoutStep`, `FitnessSnapshot`, `WellnessDay`, `DayOverride`, `ExternalSportConfig`.
- `engine/calibration.py` — Jack Daniels VDOT & pace zones (`0.66–0.72` VDOT easy band), Karvonen HR zones, stream-first submaximal VDOT calibration (120d recency & stream-weighted), HR-vs-pace regression, Riegel durability race predictions.
- `engine/stream_analysis.py` — O(N) sliding-window intra-run analysis: 6-min peak velocity, Pa:Hr aerobic decoupling, and clean steady-state blocks (12m/8m/5m) excluding warm-up, cooldown & rest pauses.
- `engine/metrics.py` — Dual-load physiology: sex-specific Banister TRIMP + GAP rTSS (Cardio CTL 42d / ATL 7d) and impact-weighted Orthopedic/Tendon load (CTL 56d / ATL 7d), uncoupled EWMA ACWR, monotony/strain, steady-state Efficiency Factor.
- `engine/digital_twin.py` — Personal physiological parameter fitting: Critical Speed (CS) & D' envelope, runner archetype, personal fatigue decay `tau_atl`, aerobic durability index, Bayesian RPE tolerance.
- `engine/wellness.py` — Biometric readiness & recovery model (EWMA HRV supporting both rMSSD & Apple Watch SDNN, 2-day RHR delta, acute vs. chronic sleep debt, alcohol-rebound vs. illness differentiation).
- `engine/external_sport.py` — Concurrent sport load modeling (e.g. Sunday amateur football: MD-1 / MD+1 / MD+2 recovery protection, seasonal breaks).
- `engine/optimizer.py` — 2-phase Beam Search + Simulated Annealing 21-day trajectory optimizer with 6-part multi-objective scoring, Nielsen 30d single-session spike guardrail, 5-day minimum spacing between `LONG_RUN`s, and Bosquet exponential taper.
- `engine/planner.py` — Macro periodization (base/build/peak/taper/deload), weekly target minutes, and coach rationale generation.
- `engine/workouts.py` — Structured workout builder (Easy, Economy, Long Run, Strides, Progression, Norwegian Sub-Threshold Cruise, Threshold/VO2max Intervals, 6-min Assessment).
- `engine/joint_run.py` — Joint Run ("Samenloopdag") post-processor aligning two runners step-for-step while preserving the slower runner's structure and adding load-compensated solo continuation for the faster runner.
- `engine/adherence.py` — Planned-vs-actual workout adherence scoring (duration, distance, composite % & band).
- `engine/audit.py` — Automated physiological safety & consistency checks.
