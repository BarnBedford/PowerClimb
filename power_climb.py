#!/usr/bin/env python3
"""
PowerClimb - Cycling power estimator for Strava KOM segments.

Usage:
    python power_climb.py                     # interactive: enter segment ID
    python power_climb.py --id 12345678       # analyse a single segment
    python power_climb.py --id 12345678 --mass 72 --cda 0.30 --wind -1.5

The physics model uses the standard road-cycling power equation:
    P_total = P_gravity + P_rolling + P_aero + P_drivetrain_loss

Run `python power_climb.py --help` for all options.
"""

import argparse
import math
import os
import sys
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from urllib.parse import parse_qs, urlparse

import requests

import config

# ---------------------------------------------------------------------------
# Strava OAuth helpers
# ---------------------------------------------------------------------------

TOKEN_FILE = os.path.join(os.path.dirname(__file__), ".strava_token")


def _save_token(token_data: dict) -> None:
    import json
    with open(TOKEN_FILE, "w") as f:
        json.dump(token_data, f)


def _load_token() -> dict | None:
    import json
    if not os.path.exists(TOKEN_FILE):
        return None
    with open(TOKEN_FILE) as f:
        return json.load(f)


def _refresh_token(token_data: dict) -> dict:
    resp = requests.post(
        "https://www.strava.com/oauth/token",
        data={
            "client_id": config.STRAVA_CLIENT_ID,
            "client_secret": config.STRAVA_CLIENT_SECRET,
            "grant_type": "refresh_token",
            "refresh_token": token_data["refresh_token"],
        },
        timeout=15,
    )
    resp.raise_for_status()
    new_token = resp.json()
    _save_token(new_token)
    return new_token


def get_access_token() -> str:
    """Return a valid access token, refreshing or initiating OAuth as needed."""
    token_data = _load_token()

    if token_data:
        if token_data.get("expires_at", 0) > time.time() + 60:
            return token_data["access_token"]
        print("Refreshing Strava token...")
        token_data = _refresh_token(token_data)
        return token_data["access_token"]

    # First-time OAuth flow
    print("\n--- Strava OAuth ---")
    auth_url = (
        f"https://www.strava.com/oauth/authorize"
        f"?client_id={config.STRAVA_CLIENT_ID}"
        f"&redirect_uri={config.STRAVA_REDIRECT_URI}"
        f"&response_type=code"
        f"&scope=read,activity:read_all"
    )
    print(f"Opening browser for Strava authorisation...\n{auth_url}\n")

    auth_code: list[str] = []

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            qs = parse_qs(urlparse(self.path).query)
            if "code" in qs:
                auth_code.append(qs["code"][0])
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"<h1>Authorised! You can close this tab.</h1>")

        def log_message(self, *args):
            pass  # suppress server log noise

    server = HTTPServer(("localhost", 8080), _Handler)
    t = Thread(target=server.handle_request, daemon=True)
    t.start()
    webbrowser.open(auth_url)
    print("Waiting for browser callback on http://localhost:8080 ...")
    t.join(timeout=120)

    if not auth_code:
        sys.exit("Timed out waiting for Strava authorisation.")

    resp = requests.post(
        "https://www.strava.com/oauth/token",
        data={
            "client_id": config.STRAVA_CLIENT_ID,
            "client_secret": config.STRAVA_CLIENT_SECRET,
            "code": auth_code[0],
            "grant_type": "authorization_code",
        },
        timeout=15,
    )
    resp.raise_for_status()
    token_data = resp.json()
    _save_token(token_data)
    print("Strava authorisation successful.\n")
    return token_data["access_token"]


# ---------------------------------------------------------------------------
# Strava API calls
# ---------------------------------------------------------------------------

BASE_URL = "https://www.strava.com/api/v3"


class StravaClient:
    """
    Rate-limit-aware wrapper around Strava API GET requests.

    Tracks requests within the current 15-minute window using both a local
    counter and Strava's X-RateLimit-Usage response header. Pre-emptively
    sleeps until the next window boundary when usage approaches the threshold.
    On a 429 response, waits until the next window boundary and retries
    (loop-based, not recursive). Raises RuntimeError after 3 consecutive 429s.
    """

    WINDOW_MINUTES = 15

    def __init__(self, threshold: int = 90) -> None:
        self._threshold = threshold
        self._window_start: float = self._current_window_start()
        self._requests_this_window: int = 0
        self._last_usage: int = 0    # from X-RateLimit-Usage header
        self._last_limit: int = 100  # from X-RateLimit-Limit header

    # ------------------------------------------------------------------
    # Window boundary helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _current_window_start() -> float:
        """Unix timestamp of the start of the current 15-min window."""
        now = time.time()
        return now - (now % (StravaClient.WINDOW_MINUTES * 60))

    @staticmethod
    def _seconds_until_next_window() -> float:
        """Seconds until the next 15-min window, plus a 5 s safety buffer."""
        now = time.time()
        window_secs = StravaClient.WINDOW_MINUTES * 60
        return (window_secs - now % window_secs) + 5.0

    def _check_window_reset(self) -> None:
        """Reset local counter when a new 15-min window has started."""
        new_start = self._current_window_start()
        if new_start > self._window_start:
            self._window_start = new_start
            self._requests_this_window = 0
            self._last_usage = 0

    # ------------------------------------------------------------------
    # Header parsing
    # ------------------------------------------------------------------

    def _update_from_headers(self, headers: dict) -> None:
        """Parse X-RateLimit-Usage and X-RateLimit-Limit from response headers.
        Both contain two comma-separated values: short_window,daily."""
        for attr, hdr in (
            ("_last_usage", "X-RateLimit-Usage"),
            ("_last_limit", "X-RateLimit-Limit"),
        ):
            val = headers.get(hdr, "")
            if val:
                try:
                    setattr(self, attr, int(val.split(",")[0].strip()))
                except ValueError:
                    pass

    # ------------------------------------------------------------------
    # Status and throttle
    # ------------------------------------------------------------------

    def print_rate_status(self) -> None:
        """Print current window usage so the user can track API budget."""
        wait = self._seconds_until_next_window() - 5.0
        m, s = divmod(int(wait), 60)
        usage = self._last_usage or self._requests_this_window
        print(
            f"  [Rate] {usage}/{self._last_limit} requests used this window "
            f"(resets in {m}m{s:02d}s)",
            flush=True,
        )

    def _pre_emptive_throttle(self) -> None:
        """Sleep until the next window if usage has reached the threshold."""
        usage = self._last_usage or self._requests_this_window
        if usage >= self._threshold:
            wait = self._seconds_until_next_window()
            m, s = divmod(int(wait), 60)
            print(
                f"  [Rate] Threshold {self._threshold} reached "
                f"({usage}/{self._last_limit}). "
                f"Waiting {m}m{s:02d}s for next window...",
                flush=True,
            )
            time.sleep(wait)
            self._check_window_reset()

    # ------------------------------------------------------------------
    # Core GET
    # ------------------------------------------------------------------

    def get(self, path: str, token: str, **params) -> dict:
        """
        Make a rate-limit-aware GET to the Strava API.
        Applies pre-emptive throttle, reads response headers, and retries
        up to 3 times on 429 (waiting for the next window each time).
        """
        self._check_window_reset()
        self._pre_emptive_throttle()

        max_retries = 3
        for attempt in range(max_retries):
            resp = requests.get(
                f"{BASE_URL}{path}",
                headers={"Authorization": f"Bearer {token}"},
                params=params,
                timeout=15,
            )
            self._update_from_headers(resp.headers)
            self._requests_this_window += 1

            if resp.status_code == 429:
                wait = self._seconds_until_next_window()
                m, s = divmod(int(wait), 60)
                print(
                    f"  [429] Rate limited by Strava. Waiting {m}m{s:02d}s "
                    f"(attempt {attempt + 1}/{max_retries})...",
                    flush=True,
                )
                time.sleep(wait)
                self._check_window_reset()
                continue

            resp.raise_for_status()
            return resp.json()

        raise RuntimeError(
            f"Strava API rate limit persisted after {max_retries} retries on {path}."
        )


# Module-level singleton — shared by power_climb.py and kom_finder.py
# (kom_finder imports fetch_segment / fetch_segment_streams from here,
#  so both files use this one client instance transparently)
_strava_client = StravaClient(threshold=config.RATE_LIMIT_THRESHOLD)


def _get(path: str, token: str, **params) -> dict:
    """Compatibility shim — delegates to the shared StravaClient singleton."""
    return _strava_client.get(path, token, **params)


def fetch_segment(segment_id: int, token: str) -> dict:
    return _get(f"/segments/{segment_id}", token)


def fetch_segment_streams(segment_id: int, token: str, resolution: str = "high") -> dict:
    """Returns dict keyed by stream type: distance, altitude, latlng."""
    data = _get(
        f"/segments/{segment_id}/streams",
        token,
        keys="distance,altitude,latlng",
        resolution=resolution,
        series_type="distance",
    )
    return {s["type"]: s["data"] for s in data}


def fetch_segment_leaderboard(segment_id: int, token: str) -> dict:
    """Fetch top leaderboard entry (KOM). May be restricted for free accounts."""
    try:
        data = _get(f"/segments/{segment_id}/leaderboard", token, per_page=1)
        return data
    except requests.HTTPError as e:
        if e.response is not None and e.response.status_code in (401, 403):
            print("  (Leaderboard restricted for this account - using xoms KOM time from segment data)")
            return {}
        raise


# ---------------------------------------------------------------------------
# Physics model
# ---------------------------------------------------------------------------

def effective_wind_speed(wind_ms: float, wind_dir_deg: float) -> float:
    """Project wind onto the rider's direction of travel (positive = headwind)."""
    return wind_ms * math.cos(math.radians(wind_dir_deg))


def power_to_hold_speed(
    speed_ms: float,
    grade_pct: float,
    mass_kg: float,
    crr: float,
    cda: float,
    rho: float,
    wind_ms: float = 0.0,
    wind_dir_deg: float = 0.0,
    g: float = 9.80665,
    drivetrain_eff: float = 0.97,
) -> float:
    """
    Return power (Watts) required to hold `speed_ms` on a slope of `grade_pct` %.

    Power components:
        P_gravity   = m * g * v * sin(θ)
        P_rolling   = m * g * v * cos(θ) * Crr
        P_aero      = 0.5 * rho * CdA * (v + v_wind)² * v
        P_total     = (P_gravity + P_rolling + P_aero) / drivetrain_eff
    """
    theta = math.atan(grade_pct / 100.0)  # gradient angle in radians
    sin_theta = math.sin(theta)
    cos_theta = math.cos(theta)

    v_wind = effective_wind_speed(wind_ms, wind_dir_deg)
    v_air = speed_ms + v_wind  # airspeed

    p_gravity = mass_kg * g * speed_ms * sin_theta
    p_rolling = mass_kg * g * speed_ms * cos_theta * crr
    p_aero = 0.5 * rho * cda * (v_air ** 2) * speed_ms

    p_mechanical = p_gravity + p_rolling + p_aero
    return p_mechanical / drivetrain_eff


def speed_for_time(distance_m: float, time_s: float) -> float:
    """Average speed in m/s over the segment."""
    return distance_m / time_s


# ---------------------------------------------------------------------------
# Segment analysis
# ---------------------------------------------------------------------------

def parse_kom_time(kom_str: str) -> float | None:
    """Parse KOM time string ('1:23:45', '23:45', '45s') to seconds."""
    if not kom_str:
        return None
    kom_str = kom_str.strip()
    if kom_str.endswith("s"):
        return float(kom_str[:-1])
    parts = kom_str.split(":")
    if len(parts) == 2:
        return int(parts[0]) * 60 + float(parts[1])
    if len(parts) == 3:
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
    return None


def compute_section_grades(
    distances: list[float],
    altitudes: list[float],
    min_section_m: float = 20,
    max_grade_pct: float = 35.0,
) -> list[dict]:
    """
    Build a list of sections from stream data.
    Each section: {dist_start, dist_end, length_m, elev_start, elev_end, grade_pct}

    GPS/barometric altitude streams often contain noise spikes that produce
    physically impossible grades (e.g. 200%+).  Sections whose computed grade
    exceeds ±max_grade_pct are clamped to that limit so that a single bad
    data point cannot corrupt the weighted-average power estimate.
    35 % is already an extremely steep road; adjust via the parameter if needed.
    """
    sections = []
    for i in range(1, len(distances)):
        dx = distances[i] - distances[i - 1]
        dz = altitudes[i] - altitudes[i - 1]
        if dx < 0.1:
            continue
        grade = (dz / dx) * 100.0
        # Clamp noise spikes to a physically plausible range
        grade = max(-max_grade_pct, min(max_grade_pct, grade))
        if sections and sections[-1]["length_m"] < min_section_m:
            # merge tiny previous section into this one
            prev = sections.pop()
            dx += prev["length_m"]
            dz += prev["elev_end"] - prev["elev_start"]
            merged_grade = (dz / dx) * 100.0
            merged_grade = max(-max_grade_pct, min(max_grade_pct, merged_grade))
            sections.append({
                "dist_start": prev["dist_start"],
                "dist_end": distances[i],
                "length_m": prev["length_m"] + (distances[i] - distances[i - 1]),
                "elev_start": prev["elev_start"],
                "elev_end": altitudes[i],
                "grade_pct": merged_grade,
            })
        else:
            sections.append({
                "dist_start": distances[i - 1],
                "dist_end": distances[i],
                "length_m": dx,
                "elev_start": altitudes[i - 1],
                "elev_end": altitudes[i],
                "grade_pct": grade,
            })
    return sections


def analyse_segment(
    segment_id: int,
    token: str,
    mass_kg: float,
    crr: float,
    cda: float,
    rho: float,
    wind_ms: float,
    wind_dir_deg: float,
    drivetrain_eff: float,
    g: float,
    target_beat_by_s: float,
    stream_resolution: str,
    min_section_m: float,
) -> None:
    print(f"\n{'='*60}")
    print(f"Fetching segment {segment_id}...")

    seg = fetch_segment(segment_id, token)

    name = seg.get("name", "Unknown")
    distance_m = float(seg.get("distance", 0))
    avg_grade = float(seg.get("average_grade", 0))
    max_grade = float(seg.get("maximum_grade", 0))
    elev_low = seg.get("elevation_low")
    elev_high = seg.get("elevation_high")
    total_elev_gain = seg.get("total_elevation_gain", 0)
    climb_cat = seg.get("climb_category", 0)
    activity_type = seg.get("activity_type", "?")

    # KOM time - try xoms first (segment detail), then leaderboard
    kom_time_s = None
    kom_source = "unknown"
    xoms = seg.get("xoms", {})
    if xoms:
        kom_str = xoms.get("kom") or xoms.get("overall")
        if kom_str:
            kom_time_s = parse_kom_time(kom_str)
            kom_source = "xoms (segment detail)"

    if kom_time_s is None:
        print("  Checking leaderboard for KOM time...")
        lb = fetch_segment_leaderboard(segment_id, token)
        entries = lb.get("entries", [])
        if entries:
            kom_time_s = float(entries[0].get("elapsed_time", 0))
            kom_source = "leaderboard"

    print(f"\nSegment: {name}  (ID {segment_id})")
    print(f"  Activity type : {activity_type}")
    print(f"  Distance      : {distance_m:.0f} m")
    print(f"  Avg grade     : {avg_grade:.1f}%")
    print(f"  Max grade     : {max_grade:.1f}%")
    if elev_low is not None and elev_high is not None:
        print(f"  Elevation     : {elev_low:.0f} – {elev_high:.0f} m  "
              f"(gain {total_elev_gain:.0f} m)")
    print(f"  Climb cat     : {climb_cat}")
    if kom_time_s is not None:
        mins, secs = divmod(int(kom_time_s), 60)
        hrs, mins = divmod(mins, 60)
        if hrs:
            print(f"  KOM time      : {hrs}:{mins:02d}:{secs:02d}  ({kom_source})")
        else:
            print(f"  KOM time      : {mins}:{secs:02d}  ({kom_source})")
    else:
        print("  KOM time      : Not available")

    if kom_time_s is None or distance_m < 1:
        print("\n  Cannot calculate power: missing KOM time or distance.")
        return

    target_time_s = kom_time_s - target_beat_by_s
    if target_time_s <= 0:
        print("  Target time is zero or negative - check TARGET_BEAT_BY_S.")
        return

    avg_speed = speed_for_time(distance_m, target_time_s)
    print(f"\n  Target time   : {int(target_time_s//60)}:{int(target_time_s%60):02d}  "
          f"(beat KOM by {target_beat_by_s:.0f} s)")
    print(f"  Target speed  : {avg_speed*3.6:.1f} km/h  ({avg_speed:.2f} m/s)")

    # --- Overall average-grade power ---
    p_avg = power_to_hold_speed(
        avg_speed, avg_grade, mass_kg, crr, cda, rho,
        wind_ms, wind_dir_deg, g, drivetrain_eff,
    )
    print(f"\n  Power (avg grade {avg_grade:.1f}%): {p_avg:.0f} W")
    if mass_kg > 0:
        print(f"  W/kg           : {p_avg / mass_kg:.2f}")

    # --- Per-section analysis from streams ---
    print(f"\n  Fetching elevation stream (resolution={stream_resolution})...")
    try:
        streams = fetch_segment_streams(segment_id, token, stream_resolution)
    except requests.HTTPError as e:
        print(f"  Could not fetch streams: {e}")
        streams = {}

    if "distance" in streams and "altitude" in streams:
        dists = streams["distance"]
        alts = streams["altitude"]

        sections = compute_section_grades(dists, alts, min_section_m)
        total_dist = sum(s["length_m"] for s in sections)

        print(f"\n  Per-section power breakdown ({len(sections)} sections):")
        print(f"  {'From':>6} {'To':>6} {'Len':>6} {'Grade':>7} {'Speed':>7} {'Power':>7} {'W/kg':>6}")
        print(f"  {'-'*6} {'-'*6} {'-'*6} {'-'*7} {'-'*7} {'-'*7} {'-'*6}")

        section_powers = []
        weighted_power = 0.0

        for s in sections:
            # Assume rider holds the same average speed everywhere (constant pace effort).
            # A more advanced model could vary speed by grade; this shows power variation.
            p = power_to_hold_speed(
                avg_speed, s["grade_pct"], mass_kg, crr, cda, rho,
                wind_ms, wind_dir_deg, g, drivetrain_eff,
            )
            section_powers.append(p)
            weighted_power += p * s["length_m"]

            print(
                f"  {s['dist_start']:>6.0f} {s['dist_end']:>6.0f} "
                f"{s['length_m']:>6.0f}m "
                f"{s['grade_pct']:>+6.1f}% "
                f"{avg_speed*3.6:>6.1f}k "
                f"{p:>7.0f}W "
                f"{p/mass_kg:>5.2f}"
            )

        weighted_avg = weighted_power / total_dist if total_dist else 0
        peak_p = max(section_powers)
        min_p = min(section_powers)

        print(f"\n  Distance-weighted avg power : {weighted_avg:.0f} W  ({weighted_avg/mass_kg:.2f} W/kg)")
        print(f"  Peak section power          : {peak_p:.0f} W  ({peak_p/mass_kg:.2f} W/kg)")
        print(f"  Minimum section power       : {min_p:.0f} W  ({min_p/mass_kg:.2f} W/kg)")

        # NP-like estimate (mean of 4th powers, to the 0.25)
        if section_powers:
            np_est = (sum(p**4 for p in section_powers) / len(section_powers)) ** 0.25
            print(f"  Normalised power estimate   : {np_est:.0f} W  ({np_est/mass_kg:.2f} W/kg)")
    else:
        print("  No stream data available for per-section breakdown.")

    # --- Parameter summary ---
    print(f"\n  --- Parameters used ---")
    print(f"  Mass (rider+bike+kit) : {mass_kg} kg")
    print(f"  Rolling resistance    : Crr = {crr}")
    print(f"  Drag area             : CdA = {cda} m²")
    print(f"  Air density           : ρ   = {rho} kg/m³")
    print(f"  Wind speed            : {wind_ms} m/s  ({wind_dir_deg}° relative)")
    print(f"  Drivetrain efficiency : {drivetrain_eff*100:.0f}%")
    print(f"{'='*60}\n")


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Estimate cycling power required to beat a Strava KOM.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--id", type=int, dest="segment_id", metavar="SEGMENT_ID",
                   help="Strava segment ID to analyse")
    p.add_argument("--mass", type=float, default=config.MASS_KG,
                   help="Total mass: rider + bike + kit (kg)")
    p.add_argument("--crr", type=float, default=config.CRR,
                   help="Rolling resistance coefficient")
    p.add_argument("--cda", type=float, default=config.CDA,
                   help="Drag area CdA (m²)")
    p.add_argument("--rho", type=float, default=config.RHO,
                   help="Air density (kg/m³)")
    p.add_argument("--wind", type=float, default=config.WIND_MS,
                   help="Wind speed m/s (positive=headwind)")
    p.add_argument("--wind-dir", type=float, default=config.WIND_DIRECTION_DEG,
                   help="Wind direction relative to travel (0=headwind, 180=tailwind)")
    p.add_argument("--driveeff", type=float, default=config.DRIVETRAIN_EFF,
                   help="Drivetrain efficiency (0-1)")
    p.add_argument("--beat-by", type=float, default=config.TARGET_BEAT_BY_S,
                   help="Seconds faster than KOM to target")
    p.add_argument("--resolution", choices=["low", "medium", "high"],
                   default=config.STREAM_RESOLUTION,
                   help="Elevation stream resolution")
    p.add_argument("--min-section", type=float, default=config.MIN_SECTION_M,
                   help="Min section length (m) for per-section breakdown")
    return p


def main() -> None:
    # Ensure UTF-8 output on Windows terminals
    if sys.stdout.encoding and sys.stdout.encoding.lower() not in ("utf-8", "utf8"):
        import io
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

    parser = build_parser()
    args = parser.parse_args()

    token = get_access_token()

    if args.segment_id:
        segment_ids = [args.segment_id]
    else:
        raw = input("Enter Strava segment ID(s), comma-separated: ").strip()
        segment_ids = [int(x.strip()) for x in raw.split(",") if x.strip()]

    if not segment_ids:
        sys.exit("No segment IDs provided.")

    for seg_id in segment_ids:
        analyse_segment(
            segment_id=seg_id,
            token=token,
            mass_kg=args.mass,
            crr=args.crr,
            cda=args.cda,
            rho=args.rho,
            wind_ms=args.wind,
            wind_dir_deg=args.wind_dir,
            drivetrain_eff=args.driveeff,
            g=config.G,
            target_beat_by_s=args.beat_by,
            stream_resolution=args.resolution,
            min_section_m=args.min_section,
        )
        if len(segment_ids) > 1:
            time.sleep(1)  # polite rate-limiting between multiple segments


if __name__ == "__main__":
    main()
