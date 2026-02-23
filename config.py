"""
Rider, bike and environmental parameters for the cycling power estimator.
Edit these values to match your setup before running power_climb.py,
power_curve.py, and kom_finder.py.

Strava API credentials are loaded from a .env file in the project root.
Copy .env.example to .env and fill in your values — never commit .env.
"""

import os as _os

def _load_env(path: str = None) -> None:
    """Minimal .env loader — no external dependencies required."""
    if path is None:
        path = _os.path.join(_os.path.dirname(__file__), ".env")
    if not _os.path.exists(path):
        return
    with open(path) as _f:
        for _line in _f:
            _line = _line.strip()
            if not _line or _line.startswith("#") or "=" not in _line:
                continue
            _key, _, _val = _line.partition("=")
            _os.environ.setdefault(_key.strip(), _val.strip())

_load_env()

# ---------------------------------------------------------------------------
# Strava API credentials — loaded from .env (never hard-code here)
# ---------------------------------------------------------------------------
STRAVA_CLIENT_ID     = _os.environ.get("STRAVA_CLIENT_ID", "")
STRAVA_CLIENT_SECRET = _os.environ.get("STRAVA_CLIENT_SECRET", "")
STRAVA_REDIRECT_URI  = _os.environ.get("STRAVA_REDIRECT_URI", "http://localhost:8080/callback")

if not STRAVA_CLIENT_ID or not STRAVA_CLIENT_SECRET:
    raise EnvironmentError(
        "Strava credentials not found. "
        "Copy .env.example to .env and fill in STRAVA_CLIENT_ID and STRAVA_CLIENT_SECRET."
    )

# ---------------------------------------------------------------------------
# Rider & bike parameters
# ---------------------------------------------------------------------------

# Total mass: rider + bike + kit + water, in kg
MASS_KG = 68.1  # e.g. 70 kg rider + 8 kg bike + kit

# Coefficient of rolling resistance (Crr)
# Typical values:
#   Road clincher (28mm, 90 psi): 0.0045
#   Road tubeless (28mm):         0.0035
#   Continental GP5000:           0.0030
#   Maxxis Aspen EXO:             0.00782
CRR = 0.01

# Drag area (CdA) in m²
# Typical values:
#   Upright/sportive position:    0.40
#   Aggressive road position:     0.32
#   Time trial / aero position:   0.22
CDA = 0.45

# Air density (rho) in kg/m³
# Standard sea level:  1.225
# At 300 m altitude:  ~1.190 (Peebles is ~240 m)
# Can also be computed from temperature/altitude below.
RHO = 1.20

# Drivetrain efficiency (fraction, e.g. 0.97 = 3% loss)
DRIVETRAIN_EFF = 0.9

# Wind speed in m/s (positive = headwind, negative = tailwind)
WIND_MS = 0.0

# Wind direction relative to rider's travel direction in degrees
# 0 = direct headwind, 180 = direct tailwind
# (currently used as a simple scalar component)
WIND_DIRECTION_DEG = 0.0

# Gravitational acceleration (m/s²)
G = 9.80665

# ---------------------------------------------------------------------------
# Target time parameters
# ---------------------------------------------------------------------------

# How much faster than the KOM you want to go (seconds)
# 0 = match KOM exactly, positive = beat KOM by this many seconds
TARGET_BEAT_BY_S = 1

# ---------------------------------------------------------------------------
# Segment stream resolution
# ---------------------------------------------------------------------------
# Resolution for elevation stream from Strava: "low", "medium", "high"
# "high" gives finest detail but more API data
STREAM_RESOLUTION = "high"

# Minimum segment section length (m) for per-section power calculation
# Sections shorter than this are merged with the next
MIN_SECTION_M = 50

# ---------------------------------------------------------------------------
# Rider physiology - power curve (Critical Power / W-prime model)
# ---------------------------------------------------------------------------

# Functional Threshold Power in Watts.
# Standard definition: the highest power you can sustain for ~60 minutes.
# A common field test: 95% of your best 20-minute power.
FTP_W = 250

# Critical Power (CP) - the highest power sustainable without fatigue accumulation.
# Typically 95-105% of FTP. If set to None, defaults to FTP_W * 1.02.
CP_W = None  # e.g. 255 — set explicitly or leave None

# W-prime (W') - anaerobic work capacity in Joules.
# Typical range: 10,000–30,000 J. Reflects short-burst / sprint capacity.
# If set to None, it is estimated from FTP using a standard approximation:
#   W' ≈ (5-min power - CP) * 240  (roughly)
# Simpler default: W_PRIME_J = FTP_W * 75   (e.g. 250 W FTP → ~18,750 J)
W_PRIME_J = None  # e.g. 18000 — set explicitly or leave None

# Peak sprint power in Watts (used to cap the power curve at very short durations).
# Typical range: 800–1400 W for trained cyclists.
# If None, estimated as FTP_W * 5.0
SPRINT_PEAK_W = 1100  # None or e.g. 1200

# ---------------------------------------------------------------------------
# Power zones (as a fraction of FTP) — British Cycling / TrainingPeaks style
# ---------------------------------------------------------------------------
# These define 7 zones. You can adjust fractions or add/remove zones.
POWER_ZONES = [
    {"name": "Z1 Active Recovery", "ftp_low": 0.00, "ftp_high": 0.55},
    {"name": "Z2 Endurance",       "ftp_low": 0.55, "ftp_high": 0.75},
    {"name": "Z3 Tempo",           "ftp_low": 0.75, "ftp_high": 0.90},
    {"name": "Z4 Threshold",       "ftp_low": 0.90, "ftp_high": 1.05},
    {"name": "Z5 VO2max",          "ftp_low": 1.05, "ftp_high": 1.20},
    {"name": "Z6 Anaerobic",       "ftp_low": 1.20, "ftp_high": 1.50},
    {"name": "Z7 Neuromuscular",   "ftp_low": 1.50, "ftp_high": 999.0},
]

# ---------------------------------------------------------------------------
# Area segment search (used by kom_finder.py)
# ---------------------------------------------------------------------------

# Centre point of search area (decimal degrees, WGS84)
SEARCH_LAT = 55.6508   # Peebles town centre
SEARCH_LON = -3.1960

# Search radius in km (approximate — bounding boxes are used)
SEARCH_RADIUS_KM = 5.0

# Activity type to search: "riding" or "running"
SEARCH_ACTIVITY_TYPE = "riding"

# Minimum segment distance to consider (metres) — ignores very short segments
MIN_SEGMENT_DIST_M = 100

# Maximum segment distance to consider (metres) — ignores very long segments
MAX_SEGMENT_DIST_M = 20_000

# Only include segments with a positive average grade (climbs only)?
CLIMBS_ONLY = True

# Minimum average grade % to include (ignored if CLIMBS_ONLY is False)
MIN_AVG_GRADE_PCT = 2.0

# Cache fetched segment data locally to avoid re-hitting the API on re-runs.
# Cache file location (JSON). Delete to force a fresh fetch.
SEGMENT_CACHE_FILE = "segment_cache.json"

# Seconds to wait between segment API calls (Strava rate-limit courtesy pause)
API_PAUSE_S = 1.5

# Pre-emptive throttle: pause when this many requests have been used in the
# current 15-minute window (Strava limit is 100). Gives 10 requests of headroom.
RATE_LIMIT_THRESHOLD = 90

# Key used inside the segment cache JSON to store the explore segment-ID list.
# Must not clash with a numeric segment ID string.
EXPLORE_CACHE_KEY = "__explore_ids__"

# ---------------------------------------------------------------------------
# Output files
# ---------------------------------------------------------------------------

# Directory where all output files are written (created automatically if absent)
OUTPUT_DIR = "output"

# kom_finder outputs — timestamped so each run produces its own files
# Set to None to disable that particular output.
KOM_RESULTS_CSV   = "kom_results.csv"    # all segments analysed this run
KOM_RUN_LOG       = "kom_run_log.csv"    # append-only log across all runs

# power_curve outputs — written by `power-curve` and also by `kom-finder`
CURVE_CSV         = "power_curve.csv"    # duration,max_power,wkg,zone,wprime_j
CURVE_PNG         = "power_curve.png"    # saved chart (requires matplotlib)
