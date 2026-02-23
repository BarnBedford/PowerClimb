# PowerClimb

A Python toolkit for finding beatable Strava cycling KOM segments using a physics-based power model and your personal power-duration curve.

Given a search area and your rider parameters (FTP, weight, CdA etc.), PowerClimb fetches every cycling segment in the area from Strava, estimates the power required to beat the current KOM, and filters down to the segments that are realistically achievable.

---

## Inspiration

This project was inspired by **Stephen Royle's** post [*King of the Mountain: using R to bag a Strava KOM*](https://quantixed.org/2024/07/20/king-of-the-mountain-using-r-to-bag-a-strava-kom/) (July 2024), which applied the same concept to running segments using R and the Strava API. PowerClimb takes the same idea and extends it to cycling with a physics power model and a physiological power-duration curve.

---

## Features

- **Physics power model** — calculates watts required using gravity, rolling resistance, aerodynamic drag, and drivetrain loss
- **Stream-based Normalised Power** — fetches Strava's elevation streams to compute a 4th-power NP estimate across each segment's actual gradient profile, rather than using the average grade alone
- **CP / W-prime power-duration curve** — models your personal power capacity at any duration from sprint to hour-long effort using Critical Power and W-prime, derived from your FTP
- **Area KOM finder** — scans all Strava segments within a radius of any location, filters by feasibility, and ranks them by how much margin you have
- **Rate-limit-aware API client** — respects Strava's 100 req/15 min limit with pre-emptive throttling, window-boundary-aware retry, and segment ID caching to minimise API usage
- **Output files** — per-run results CSV with Strava URLs, an append-only run log for tracking across sessions, and power curve CSV + PNG

---

## Requirements

- Python 3.13+
- [uv](https://docs.astral.sh/uv/) (recommended) or pip
- A Strava API application (free) — see [Strava API settings](https://www.strava.com/settings/api)
- `matplotlib` and `numpy` (optional, for PNG power curve output)

---

## Setup

### 1. Clone and install

```bash
git clone https://github.com/BarnBedford/PowerClimb.git
cd PowerClimb
uv sync               # basic install
uv sync --extra plot  # include matplotlib/numpy for PNG output
```

### 2. Configure Strava API credentials

Create a Strava API application at https://www.strava.com/settings/api. Set the **Authorization Callback Domain** to `localhost`.

Copy the provided template and fill in your credentials:

```bash
cp .env.example .env
```

Then edit `.env`:

```
STRAVA_CLIENT_ID=123456
STRAVA_CLIENT_SECRET=abc123...
STRAVA_REDIRECT_URI=http://localhost:8080/callback
```

`.env` is gitignored and never committed — your credentials stay local only.

### 3. Configure your rider parameters

Edit `config.py`:

```python
# Rider & bike
MASS_KG          = 75.0    # total mass: rider + bike + kit (kg)
CDA              = 0.40    # drag area (m²) — ~0.32 aggressive, ~0.45 upright
CRR              = 0.005   # rolling resistance — road tyres ~0.004–0.006
DRIVETRAIN_EFF   = 0.97    # drivetrain efficiency (0–1)

# Physiology
FTP_W            = 250     # Functional Threshold Power (watts)

# Search area
SEARCH_LAT       = 55.6508
SEARCH_LON       = -3.1960
SEARCH_RADIUS_KM = 5.0
```

---

## Usage

All three tools authenticate via Strava OAuth on first run — a browser window will open automatically.

### Power curve

Show your power-duration curve and zone table:

```bash
uv run power-curve
uv run power-curve --ftp 280 --mass 72
uv run power-curve --plot               # interactive matplotlib chart
uv run power-curve --save               # save CSV + PNG to output/
```

**Example output:**
```
Rider Power Curve
  CP  (critical power) : 255 W   (3.54 W/kg)
  W'  (anaerobic cap.) : 18750 J
  FTP                  : 250 W   (3.47 W/kg)
  Sprint peak          : 1100 W

Duration    Power (W)   W/kg    W' remaining
  10 s       2125 W     29.5    0 J  (depleted)
   1 min      562 W      7.8    0 J  (depleted)
   5 min      317 W      4.4    13313 J
  20 min      267 W      3.7    15938 J
   1 hr       256 W      3.6    16875 J

Zone          Range         % FTP
Z1 Active Recovery   < 138 W      < 55%
Z2 Endurance        138–188 W    55–75%
Z3 Tempo            188–213 W    75–85%
Z4 Threshold        213–263 W    85–105%
Z5 VO2max           263–300 W   105–120%
Z6 Anaerobic        300–450 W   120–180%
Z7 Neuromuscular    > 450 W      > 180%
```

---

### Single segment analysis

Analyse one segment by its Strava ID:

```bash
uv run power-climb --id 871229
uv run power-climb --id 871229 --mass 70 --cda 0.32 --wind -1.5
```

**Example output:**
```
Burnside Climb  (ID 871229)
  Distance     : 1982 m
  Avg grade    : 9.0 %
  KOM time     : 8:40  (520 s)

Target time    : 8:39  (519 s)  (beat by 1 s)
Avg speed      : 13.74 km/h  (3.82 m/s)

Power required (avg grade) : 299 W
Power required (NP stream) : 318 W

Rider capacity at 519 s    : 291 W
  → NOT feasible  (short by 27 W at this duration)
```

---

### KOM finder

Scan an area and find every segment you can beat:

```bash
uv run kom-finder
uv run kom-finder --lat 55.65 --lon -3.20 --radius 5
uv run kom-finder --ftp 280 --mass 70
uv run kom-finder --climbs --min-dist 500    # climbs ≥ 500 m only
uv run kom-finder --no-cache                 # force re-fetch from API
uv run kom-finder --show-all                 # also show near-misses
```

**Example output:**
```
================================================================================
BEATABLE SEGMENTS  (8 of 43 — beat KOM by >= 1 s)
================================================================================
   #  Segment                              Dist   Grade  KOM          Required            Capacity    Margin              Zone
  --  ----------------------------------------------------------------------------...
   1. Burnside Climb                       1982m   +9.0%  KOM    8:40  Need  318W (4.41W/kg)  Cap  291W    +27W  (+8.5%)   Z5 VO2max
   2. Glack Hope Climb                     1445m   +6.2%  KOM    8:52  Need  150W (2.08W/kg)  Cap  290W   +140W (+93.5%)   Z2 Endurance
   ...

  Results CSV   : output/kom_results_20260223_143211.csv
  Run log       : output/kom_run_log.csv
  Curve CSV     : output/power_curve.csv
  Curve PNG     : output/power_curve.png
```

#### Output files

| File | Description |
|------|-------------|
| `output/kom_results_YYYYMMDD_HHMMSS.csv` | Full per-segment results with Strava URLs, power figures, feasibility, and W/kg — one file per run |
| `output/kom_run_log.csv` | Append-only summary log — one row per run, useful for tracking changes between sessions |
| `output/power_curve.csv` | Power-duration table for the rider's current curve |
| `output/power_curve.png` | Power-duration chart |

---

## Physics model

Power is calculated as:

```
P = (P_gravity + P_rolling + P_aero) / drivetrain_efficiency

P_gravity = m · g · v · sin(θ)
P_rolling = m · g · v · cos(θ) · Crr
P_aero    = 0.5 · ρ · CdA · (v + v_wind)² · v
```

Where `θ` is the gradient angle and `v_wind` is the wind component along the direction of travel.

The **stream-based Normalised Power** estimate fetches Strava's altitude stream, computes per-section gradients (clamped to ±35% to filter GPS noise), and applies the standard 4th-power NP formula:

```
NP = ( Σ p⁴ · Δd / Σ Δd ) ^ (1/4)
```

This weights hard sections more heavily — giving a more realistic physiological cost estimate than a simple average — and descent sections are floored at 0 W.

---

## Power-duration model

Uses the **Critical Power / W-prime** two-parameter model:

```
P(t) = CP + W' / t
```

- **CP** (Critical Power) ≈ FTP × 1.02 — the highest power sustainable indefinitely
- **W'** (W-prime) ≈ FTP × 75 — the anaerobic work capacity in joules

Both can be overridden via CLI flags or `config.py`.

---

## CLI reference

```
uv run power-curve  [--ftp W] [--cp W] [--wprime J] [--sprint W] [--mass kg]
                    [--duration s] [--power W] [--plot] [--save]
                    [--output-dir DIR] [--curve-csv FILE] [--curve-png FILE]

uv run power-climb  [--id SEGMENT_ID] [--mass kg] [--cda m2] [--crr N]
                    [--rho kg/m3] [--wind m/s] [--wind-dir deg] [--driveeff N]
                    [--ftp W] [--beat-by s]

uv run kom-finder   [--lat DEG] [--lon DEG] [--radius km]
                    [--ftp W] [--cp W] [--wprime J] [--sprint W]
                    [--mass kg] [--cda m2] [--crr N] [--wind m/s]
                    [--min-dist m] [--max-dist m] [--climbs] [--min-grade %]
                    [--beat-by s] [--no-cache] [--show-all]
                    [--output-dir DIR] [--results-csv FILE]
                    [--run-log FILE] [--curve-csv FILE] [--curve-png FILE]
```

Run any command with `--help` for full details.

---

## Project structure

```
PowerClimb/
├── config.py          # All tweakable parameters (credentials, rider, physics, outputs)
├── power_climb.py     # Physics model, Strava OAuth + API client, single-segment CLI
├── power_curve.py     # CP/W-prime power-duration curve, zone table, CSV/PNG output
├── kom_finder.py      # Area segment discovery, feasibility filter, ranked output
├── pyproject.toml     # uv/hatchling project file
└── output/            # Generated files (gitignored)
```

---

## Notes

- Strava's API rate limit is **100 requests per 15-minute window**. The tool pre-emptively throttles at 90 and retries at the next window boundary. Segment IDs discovered by the explore API are cached locally (`segment_cache.json`) to avoid repeating the 25-call grid scan on subsequent runs.
- First run will open a browser for Strava OAuth. The token is cached in `.strava_token` (gitignored).
- The `--no-cache` flag forces a full re-fetch from the API, which will consume your rate limit budget quickly on large search areas.
