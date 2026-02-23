#!/usr/bin/env python3
"""
kom_finder.py — Find beatable cycling KOM segments in an area.

Workflow:
  1. Build a grid of bounding boxes covering the search area (like the R script).
  2. Call Strava's segment explore API for each bounding box.
  3. Fetch detailed data (distance, grade, KOM time, elevation) for each unique segment.
  4. For each segment, compute the power required to beat the KOM.
  5. Check feasibility against the rider's power-duration curve (from power_curve.py).
  6. Print a ranked shortlist of segments the rider can realistically beat.
  7. Optionally cache results to disk to avoid hammering the API on repeat runs.

Usage:
    python kom_finder.py                            # uses config.py values
    python kom_finder.py --lat 55.65 --lon -3.20   # different centre
    python kom_finder.py --radius 3 --ftp 280      # 3 km radius, 280 W FTP
    python kom_finder.py --no-cache                 # ignore cached segment data
    python kom_finder.py --min-dist 300 --climbs    # climbs ≥ 300 m only

Run `python kom_finder.py --help` for all options.
"""

from __future__ import annotations

import argparse
import csv
import datetime
import json
import math
import os
import sys
import time
from dataclasses import dataclass, field
from typing import Optional

import requests

import config
from power_climb import (
    get_access_token,
    fetch_segment,
    fetch_segment_streams,
    parse_kom_time,
    power_to_hold_speed,
    compute_section_grades,
    speed_for_time,
    _get,            # shared rate-limit-aware API shim
    _strava_client,  # singleton for status printing
)
from power_curve import RiderPowerCurve

# ---------------------------------------------------------------------------
# Geo helpers
# ---------------------------------------------------------------------------

_EARTH_RADIUS_KM = 6371.0


def km_to_deg_lat(km: float) -> float:
    """Convert kilometres to degrees of latitude."""
    return km / 111.32


def km_to_deg_lon(km: float, lat_deg: float) -> float:
    """Convert kilometres to degrees of longitude at a given latitude."""
    return km / (111.32 * math.cos(math.radians(lat_deg)))


def build_bounding_boxes(
    centre_lat: float,
    centre_lon: float,
    radius_km: float,
    grid_size: int = 5,
) -> list[str]:
    """
    Build a grid of bounding boxes covering a square area of ±radius_km around the centre.

    Returns list of strings "lat_sw,lon_sw,lat_ne,lon_ne" (Strava explore format).
    A grid_size × grid_size grid is used so each cell stays well under Strava's
    explore-endpoint area limit.
    """
    dlat = km_to_deg_lat(radius_km)
    dlon = km_to_deg_lon(radius_km, centre_lat)

    sw_lat = centre_lat - dlat
    ne_lat = centre_lat + dlat
    sw_lon = centre_lon - dlon
    ne_lon = centre_lon + dlon

    cell_lat = (ne_lat - sw_lat) / grid_size
    cell_lon = (ne_lon - sw_lon) / grid_size

    boxes = []
    for i in range(grid_size):
        for j in range(grid_size):
            lat0 = sw_lat + i * cell_lat
            lon0 = sw_lon + j * cell_lon
            lat1 = lat0 + cell_lat
            lon1 = lon0 + cell_lon
            boxes.append(f"{lat0},{lon0},{lat1},{lon1}")
    return boxes


# ---------------------------------------------------------------------------
# Strava explore
# ---------------------------------------------------------------------------

def explore_segments(
    token: str,
    bounding_box: str,
    activity_type: str = "riding",
) -> list[int]:
    """Return segment IDs from the explore endpoint for one bounding box."""
    data = _get(
        "/segments/explore",
        token,
        bounds=bounding_box,
        activity_type=activity_type,
    )
    return [s["id"] for s in data.get("segments", [])]


def collect_segment_ids(
    token: str,
    centre_lat: float,
    centre_lon: float,
    radius_km: float,
    activity_type: str,
    grid_size: int = 5,
    cache: dict | None = None,
    no_cache: bool = False,
) -> list[int]:
    """Discover all unique segment IDs in the search area.

    On the first run the full bounding-box grid is scanned (25 API calls for
    the default 5×5 grid) and the resulting ID list is stored in the cache.
    On subsequent runs the cached list is returned immediately, saving all
    25 explore requests. Pass --no-cache to force a fresh grid scan.
    """
    explore_key = config.EXPLORE_CACHE_KEY
    if cache is not None and not no_cache and explore_key in cache:
        cached_ids = cache[explore_key]
        print(
            f"Using {len(cached_ids)} cached explore segment IDs "
            f"(saved 25 API calls). Pass --no-cache to rescan the area."
        )
        return cached_ids

    boxes = build_bounding_boxes(centre_lat, centre_lon, radius_km, grid_size)
    all_ids: set[int] = set()
    print(f"Scanning {len(boxes)} bounding boxes "
          f"({grid_size}×{grid_size} grid, radius {radius_km} km)...")
    for i, box in enumerate(boxes, 1):
        try:
            ids = explore_segments(token, box, activity_type)
            new = set(ids) - all_ids
            all_ids |= new
            if new:
                print(f"  Box {i:>3}/{len(boxes)}  +{len(new):>3} new  "
                      f"(total {len(all_ids)})")
            time.sleep(0.5)
        except requests.HTTPError as e:
            print(f"  Box {i:>3}/{len(boxes)}  error: {e}")
    print(f"Found {len(all_ids)} unique segments.\n")

    result = sorted(all_ids)
    if cache is not None and not no_cache:
        cache[explore_key] = result   # persisted by the caller's _save_cache()
    return result


# ---------------------------------------------------------------------------
# Segment result dataclass
# ---------------------------------------------------------------------------

@dataclass
class SegmentResult:
    seg_id: int
    name: str
    distance_m: float
    avg_grade_pct: float
    max_grade_pct: float
    total_elev_gain_m: float
    elev_low_m: Optional[float]
    elev_high_m: Optional[float]
    climb_cat: int
    activity_type: str
    kom_time_s: Optional[float]
    target_time_s: Optional[float]          # kom_time - beat_by
    required_power_w: Optional[float]       # avg-grade power to hit target
    required_norm_power_w: Optional[float]  # weighted/stream-based estimate
    feasible: bool = False
    margin_w: Optional[float] = None        # rider_capacity - required (positive = feasible)
    margin_pct: Optional[float] = None      # margin as % of required power
    rider_capacity_w: Optional[float] = None
    power_zone: Optional[str] = None
    section_powers: list[float] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Per-segment analysis
# ---------------------------------------------------------------------------

def analyse_segment_for_finder(
    seg_id: int,
    token: str,
    curve: RiderPowerCurve,
    mass_kg: float,
    crr: float,
    cda: float,
    rho: float,
    wind_ms: float,
    wind_dir_deg: float,
    drivetrain_eff: float,
    g: float,
    beat_by_s: float,
    stream_resolution: str,
    min_section_m: float,
    pause_s: float = 1.5,
) -> Optional[SegmentResult]:
    """
    Fetch segment detail and compute required power. Returns None on failure.
    """
    try:
        time.sleep(pause_s)          # pause before every detail call
        seg = fetch_segment(seg_id, token)
    except Exception as e:
        print(f"  [{seg_id}] fetch error: {e}")
        return None

    name = seg.get("name", "Unknown")
    distance_m = float(seg.get("distance", 0) or 0)
    avg_grade = float(seg.get("average_grade", 0) or 0)
    max_grade = float(seg.get("maximum_grade", 0) or 0)
    elev_low = seg.get("elevation_low")
    elev_high = seg.get("elevation_high")
    total_elev_gain = float(seg.get("total_elevation_gain", 0) or 0)
    climb_cat = seg.get("climb_category", 0)
    activity_type = seg.get("activity_type", "?")

    # KOM time
    kom_time_s = None
    xoms = seg.get("xoms", {})
    if xoms:
        kom_str = xoms.get("kom") or xoms.get("overall")
        if kom_str:
            kom_time_s = parse_kom_time(kom_str)

    if kom_time_s is None or distance_m < 1:
        return None   # leading pause already applied above

    target_time_s = kom_time_s - beat_by_s
    if target_time_s <= 0:
        return None   # leading pause already applied above

    avg_speed = speed_for_time(distance_m, target_time_s)

    # Power at average grade
    req_power = power_to_hold_speed(
        avg_speed, avg_grade, mass_kg, crr, cda, rho,
        wind_ms, wind_dir_deg, g, drivetrain_eff,
    )

    # Try to get stream-based normalised power
    req_norm_power = None
    section_powers: list[float] = []
    try:
        time.sleep(pause_s)
        streams = fetch_segment_streams(seg_id, token, stream_resolution)
        if "distance" in streams and "altitude" in streams:
            sections = compute_section_grades(
                streams["distance"], streams["altitude"], min_section_m
            )
            if sections:
                total_dist = sum(s["length_m"] for s in sections)
                # Compute per-section power, flooring at 0 W (free-wheeling descents
                # don't reduce the physiological cost of the climb).
                for s in sections:
                    p = power_to_hold_speed(
                        avg_speed, s["grade_pct"], mass_kg, crr, cda, rho,
                        wind_ms, wind_dir_deg, g, drivetrain_eff,
                    )
                    section_powers.append(max(0.0, p))

                if total_dist > 0 and section_powers:
                    # Normalised Power (NP) — 4th-power distance-weighted mean.
                    # NP = (Σ p⁴·Δd / Σ Δd) ** (1/4)
                    # This closely mirrors the physiological cost metric used in
                    # training software and is far more robust than a linear mean:
                    # it naturally weights hard efforts more heavily, and large
                    # negative values (GPS noise on descents) are zeroed out above
                    # so they can't drag the result below the avg-grade estimate.
                    sum_p4d = sum(
                        p ** 4 * s["length_m"]
                        for p, s in zip(section_powers, sections)
                    )
                    req_norm_power = (sum_p4d / total_dist) ** 0.25
    except Exception:
        pass  # stream failure is non-fatal; fall back to avg-grade power

    # Feasibility check — use stream-weighted power if available, else avg-grade
    power_to_check = req_norm_power if req_norm_power is not None else req_power
    rider_cap = curve.max_power_for_duration(target_time_s)
    feasible = curve.can_sustain(power_to_check, target_time_s)
    margin = rider_cap - power_to_check
    margin_pct = (margin / power_to_check * 100) if power_to_check > 0 else None
    zone = curve.zone_for_power(power_to_check)

    return SegmentResult(
        seg_id=seg_id,
        name=name,
        distance_m=distance_m,
        avg_grade_pct=avg_grade,
        max_grade_pct=max_grade,
        total_elev_gain_m=total_elev_gain,
        elev_low_m=elev_low,
        elev_high_m=elev_high,
        climb_cat=climb_cat,
        activity_type=activity_type,
        kom_time_s=kom_time_s,
        target_time_s=target_time_s,
        required_power_w=req_power,
        required_norm_power_w=req_norm_power,
        feasible=feasible,
        margin_w=margin,
        margin_pct=margin_pct,
        rider_capacity_w=rider_cap,
        power_zone=zone.name if zone else None,
        section_powers=section_powers,
    )


# ---------------------------------------------------------------------------
# Caching
# ---------------------------------------------------------------------------

def _load_cache(path: str) -> dict:
    if os.path.exists(path):
        try:
            with open(path) as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def _save_cache(path: str, data: dict) -> None:
    with open(path, "w") as f:
        json.dump(data, f, indent=2)


# ---------------------------------------------------------------------------
# Output formatting
# ---------------------------------------------------------------------------

def _fmt_time(secs: Optional[float]) -> str:
    if secs is None:
        return "  —  "
    m, s = divmod(int(secs), 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def print_results(
    results: list[SegmentResult],
    mass_kg: float,
    beat_by_s: float,
    show_all: bool = False,
) -> None:
    feasible = [r for r in results if r.feasible]
    infeasible = [r for r in results if not r.feasible]

    # Sort feasible by margin descending (easiest first), then by distance
    feasible.sort(key=lambda r: (-(r.margin_pct or 0), r.distance_m))
    # Sort infeasible by margin descending (closest to achievable first)
    infeasible.sort(key=lambda r: -(r.margin_w or -1e9))

    def _row(r: SegmentResult, rank: int) -> str:
        power_w = r.required_norm_power_w or r.required_power_w or 0
        wkg = power_w / mass_kg if mass_kg else 0
        cap = r.rider_capacity_w or 0
        margin_str = f"{r.margin_w:>+7.0f}W" if r.margin_w is not None else "      — "
        margin_pct_str = f"({r.margin_pct:>+5.1f}%)" if r.margin_pct is not None else "        "
        return (
            f"  {rank:>3}. {r.name:<35.35} "
            f"{r.distance_m:>6.0f}m  "
            f"{r.avg_grade_pct:>+5.1f}%  "
            f"KOM {_fmt_time(r.kom_time_s):>8}  "
            f"Need {power_w:>5.0f}W ({wkg:.2f}W/kg)  "
            f"Cap {cap:>5.0f}W  "
            f"{margin_str} {margin_pct_str}  "
            f"{(r.power_zone or '?')}"
        )

    header = (
        f"\n  {'#':>3}  {'Segment':<35} "
        f"{'Dist':>6}  {'Grade':>5}  {'KOM':>11}  "
        f"{'Required':>17}  "
        f"{'Capacity':>9}  "
        f"{'Margin':>16}  Zone"
    )
    sep = "  " + "-" * 140

    print(f"\n{'='*80}")
    print(f"BEATABLE SEGMENTS  ({len(feasible)} of {len(results)} — beat KOM by ≥ {beat_by_s:.0f} s)")
    print(f"{'='*80}")
    if feasible:
        print(header)
        print(sep)
        for i, r in enumerate(feasible, 1):
            print(_row(r, i))
    else:
        print("  None found — try relaxing filters or adjusting power parameters.")

    if show_all and infeasible:
        print(f"\n{'='*80}")
        print(f"CLOSE BUT NOT FEASIBLE  (top {min(10, len(infeasible))} closest)")
        print(f"{'='*80}")
        print(header)
        print(sep)
        for i, r in enumerate(infeasible[:10], 1):
            print(_row(r, i))

    print()


# ---------------------------------------------------------------------------
# File outputs
# ---------------------------------------------------------------------------

def _ensure_dir(path: str) -> None:
    """Create directory (and parents) if it doesn't already exist."""
    os.makedirs(path, exist_ok=True)


def _out(output_dir: str, filename: str) -> str:
    """Return full path for an output file, ensuring the directory exists."""
    _ensure_dir(output_dir)
    return os.path.join(output_dir, filename)


def save_results_csv(
    results: list[SegmentResult],
    mass_kg: float,
    beat_by_s: float,
    run_ts: str,
    output_dir: str,
    filename: str,
) -> str:
    """
    Write every analysed segment (feasible and infeasible) to a CSV.

    Includes a clickable Strava URL for each segment so you can jump straight
    to the Strava segment page to review the KOM, map, and leaderboard.

    Returns the path of the written file.
    """
    # Sort: feasible first (easiest margin first), then infeasible (closest first)
    feasible   = sorted([r for r in results if r.feasible],
                        key=lambda r: -(r.margin_pct or 0))
    infeasible = sorted([r for r in results if not r.feasible],
                        key=lambda r: -(r.margin_w or -1e9))
    ordered = feasible + infeasible

    path = _out(output_dir, filename)
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow([
            "run_timestamp",
            "feasible",
            "rank_feasible",
            "segment_id",
            "name",
            "strava_url",
            "distance_m",
            "avg_grade_pct",
            "max_grade_pct",
            "total_elev_gain_m",
            "elev_low_m",
            "elev_high_m",
            "climb_category",
            "kom_time_s",
            "kom_time_formatted",
            "target_time_s",
            "beat_by_s",
            "required_power_w",
            "required_norm_power_w",
            "rider_capacity_w",
            "margin_w",
            "margin_pct",
            "power_zone",
            "required_wkg",
            "capacity_wkg",
        ])
        feasible_rank = 0
        for r in ordered:
            if r.feasible:
                feasible_rank += 1
            power_w = r.required_norm_power_w or r.required_power_w or 0
            writer.writerow([
                run_ts,
                r.feasible,
                feasible_rank if r.feasible else "",
                r.seg_id,
                r.name,
                f"https://www.strava.com/segments/{r.seg_id}",
                f"{r.distance_m:.0f}",
                f"{r.avg_grade_pct:.2f}",
                f"{r.max_grade_pct:.2f}",
                f"{r.total_elev_gain_m:.1f}",
                f"{r.elev_low_m:.0f}" if r.elev_low_m is not None else "",
                f"{r.elev_high_m:.0f}" if r.elev_high_m is not None else "",
                r.climb_cat,
                f"{r.kom_time_s:.1f}" if r.kom_time_s else "",
                _fmt_time(r.kom_time_s),
                f"{r.target_time_s:.1f}" if r.target_time_s else "",
                f"{beat_by_s:.0f}",
                f"{r.required_power_w:.1f}" if r.required_power_w else "",
                f"{r.required_norm_power_w:.1f}" if r.required_norm_power_w else "",
                f"{r.rider_capacity_w:.1f}" if r.rider_capacity_w else "",
                f"{r.margin_w:.1f}" if r.margin_w is not None else "",
                f"{r.margin_pct:.2f}" if r.margin_pct is not None else "",
                r.power_zone or "",
                f"{power_w / mass_kg:.3f}" if mass_kg else "",
                f"{r.rider_capacity_w / mass_kg:.3f}" if r.rider_capacity_w and mass_kg else "",
            ])
    return path


def save_run_log(
    results: list[SegmentResult],
    run_params: dict,
    run_ts: str,
    output_dir: str,
    filename: str,
) -> str:
    """
    Append a one-row summary of this run to the persistent run log CSV.

    The log accumulates across all runs, making it easy to compare results
    when you change FTP, weight, wind, or search area between sessions.

    Returns the path of the log file.
    """
    path = _out(output_dir, filename)
    file_exists = os.path.exists(path)

    feasible   = [r for r in results if r.feasible]
    infeasible = [r for r in results if not r.feasible]
    best = feasible[0] if feasible else None   # easiest (highest margin %)

    with open(path, "a", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        if not file_exists:
            writer.writerow([
                "run_timestamp",
                "centre_lat", "centre_lon", "radius_km",
                "ftp_w", "mass_kg", "crr", "cda", "rho",
                "wind_ms", "beat_by_s",
                "segments_analysed",
                "segments_feasible",
                "segments_infeasible",
                "best_seg_id",
                "best_seg_name",
                "best_seg_url",
                "best_margin_w",
                "best_margin_pct",
                "best_required_w",
                "best_required_wkg",
            ])
        best_power = (best.required_norm_power_w or best.required_power_w) if best else None
        writer.writerow([
            run_ts,
            run_params.get("centre_lat", ""),
            run_params.get("centre_lon", ""),
            run_params.get("radius_km", ""),
            run_params.get("ftp_w", ""),
            run_params.get("mass_kg", ""),
            run_params.get("crr", ""),
            run_params.get("cda", ""),
            run_params.get("rho", ""),
            run_params.get("wind_ms", ""),
            run_params.get("beat_by_s", ""),
            len(results),
            len(feasible),
            len(infeasible),
            best.seg_id if best else "",
            best.name if best else "",
            f"https://www.strava.com/segments/{best.seg_id}" if best else "",
            f"{best.margin_w:.1f}" if best and best.margin_w is not None else "",
            f"{best.margin_pct:.2f}" if best and best.margin_pct is not None else "",
            f"{best_power:.1f}" if best_power else "",
            f"{best_power / run_params['mass_kg']:.3f}"
                if best_power and run_params.get("mass_kg") else "",
        ])
    return path


# ---------------------------------------------------------------------------
# Main pipeline
# ---------------------------------------------------------------------------

def run_kom_finder(
    centre_lat: float,
    centre_lon: float,
    radius_km: float,
    activity_type: str,
    ftp_w: float,
    cp_w: Optional[float],
    w_prime_j: Optional[float],
    sprint_w: Optional[float],
    mass_kg: float,
    crr: float,
    cda: float,
    rho: float,
    wind_ms: float,
    wind_dir_deg: float,
    drivetrain_eff: float,
    g: float,
    beat_by_s: float,
    min_dist_m: float,
    max_dist_m: float,
    climbs_only: bool,
    min_grade_pct: float,
    stream_resolution: str,
    min_section_m: float,
    cache_file: Optional[str],
    no_cache: bool,
    show_all: bool,
    api_pause_s: float,
    output_dir: Optional[str] = None,
    results_csv: Optional[str] = None,
    run_log_csv: Optional[str] = None,
    curve_csv: Optional[str] = None,
    curve_png: Optional[str] = None,
) -> list[SegmentResult]:

    # Timestamp for this run — used in filenames and log rows
    run_ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    token = get_access_token()
    _strava_client.print_rate_status()   # show budget at start of run

    # Build rider curve
    curve = RiderPowerCurve.from_ftp(
        ftp_w=ftp_w, cp_w=cp_w, w_prime_j=w_prime_j, sprint_peak_w=sprint_w
    )
    print(curve.summary())
    print(f"  Mass         : {mass_kg:.1f} kg")
    print(f"  FTP W/kg     : {ftp_w/mass_kg:.2f} W/kg\n")

    # Load cache
    cache: dict = {}
    if cache_file and not no_cache:
        cache = _load_cache(cache_file)
        if cache:
            print(f"Loaded {len(cache)} cached segments from {cache_file}")

    # Discover segment IDs
    seg_ids = collect_segment_ids(
        token, centre_lat, centre_lon, radius_km, activity_type,
        cache=cache,
        no_cache=no_cache,
    )

    if not seg_ids:
        print("No segments found in the search area.")
        return []

    # Fetch & analyse each segment
    results: list[SegmentResult] = []
    skipped = 0
    print(f"Analysing {len(seg_ids)} segments...\n")

    for i, seg_id in enumerate(seg_ids, 1):
        sid_str = str(seg_id)

        # Use cache if available
        if cache_file and not no_cache and sid_str in cache:
            cached = cache[sid_str]
            # Rebuild SegmentResult from cached dict
            r = SegmentResult(**{k: v for k, v in cached.items()
                                 if k in SegmentResult.__dataclass_fields__})
        else:
            if i % 10 == 1:
                _strava_client.print_rate_status()   # every 10 segments
            print(f"  [{i:>4}/{len(seg_ids)}] {seg_id}", end="  ", flush=True)
            r = analyse_segment_for_finder(
                seg_id=seg_id,
                token=token,
                curve=curve,
                mass_kg=mass_kg,
                crr=crr,
                cda=cda,
                rho=rho,
                wind_ms=wind_ms,
                wind_dir_deg=wind_dir_deg,
                drivetrain_eff=drivetrain_eff,
                g=g,
                beat_by_s=beat_by_s,
                stream_resolution=stream_resolution,
                min_section_m=min_section_m,
                pause_s=api_pause_s,
            )
            if r is None:
                print("skipped (no KOM data)")
                skipped += 1
                continue
            print(f"{r.name[:40]}  →  {r.required_norm_power_w or r.required_power_w:.0f}W  "
                  f"{'✓ FEASIBLE' if r.feasible else '✗'}")

            # Save to cache
            if cache_file:
                cache[sid_str] = {
                    "seg_id": r.seg_id, "name": r.name,
                    "distance_m": r.distance_m, "avg_grade_pct": r.avg_grade_pct,
                    "max_grade_pct": r.max_grade_pct,
                    "total_elev_gain_m": r.total_elev_gain_m,
                    "elev_low_m": r.elev_low_m, "elev_high_m": r.elev_high_m,
                    "climb_cat": r.climb_cat, "activity_type": r.activity_type,
                    "kom_time_s": r.kom_time_s, "target_time_s": r.target_time_s,
                    "required_power_w": r.required_power_w,
                    "required_norm_power_w": r.required_norm_power_w,
                    "feasible": r.feasible, "margin_w": r.margin_w,
                    "margin_pct": r.margin_pct,
                    "rider_capacity_w": r.rider_capacity_w,
                    "power_zone": r.power_zone,
                    "section_powers": r.section_powers,
                }
                _save_cache(cache_file, cache)

        # Apply filters
        if r.distance_m < min_dist_m or r.distance_m > max_dist_m:
            skipped += 1
            continue
        if climbs_only and r.avg_grade_pct < min_grade_pct:
            skipped += 1
            continue

        results.append(r)

    print(f"\nTotal: {len(results)} segments after filtering "
          f"({skipped} skipped / no-KOM-data).")

    print_results(results, mass_kg, beat_by_s, show_all=show_all)

    # -----------------------------------------------------------------------
    # Save output files
    # -----------------------------------------------------------------------
    out_dir = output_dir or config.OUTPUT_DIR

    # 1. Per-run results CSV
    if results_csv is not None or config.KOM_RESULTS_CSV:
        fname = results_csv or config.KOM_RESULTS_CSV
        # Embed timestamp in filename so each run gets its own file
        base, ext = os.path.splitext(fname)
        ts_slug = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        stamped = f"{base}_{ts_slug}{ext}"
        p = save_results_csv(results, mass_kg, beat_by_s, run_ts, out_dir, stamped)
        print(f"  Results CSV   : {p}")

    # 2. Append-only run log
    if run_log_csv is not None or config.KOM_RUN_LOG:
        run_params = dict(
            centre_lat=centre_lat, centre_lon=centre_lon, radius_km=radius_km,
            ftp_w=ftp_w, mass_kg=mass_kg, crr=crr, cda=cda, rho=rho,
            wind_ms=wind_ms, beat_by_s=beat_by_s,
        )
        p = save_run_log(
            results, run_params, run_ts,
            out_dir, run_log_csv or config.KOM_RUN_LOG,
        )
        print(f"  Run log       : {p}")

    # 3. Power curve CSV and PNG (so you can cross-reference segment power vs curve)
    # `curve` was already built above — reuse it rather than reconstructing.
    try:
        if curve_csv is not None or config.CURVE_CSV:
            p = curve.save_csv(
                out_dir, curve_csv or config.CURVE_CSV, mass_kg=mass_kg
            )
            print(f"  Curve CSV     : {p}")
        if curve_png is not None or config.CURVE_PNG:
            try:
                p = curve.save_png(
                    out_dir, curve_png or config.CURVE_PNG, mass_kg=mass_kg
                )
                print(f"  Curve PNG     : {p}")
            except ImportError:
                print("  Curve PNG     : skipped (pip install matplotlib numpy)")
    except Exception as e:
        print(f"  Curve output  : skipped ({e})")

    print()
    return results


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Find beatable Strava KOM segments for a cyclist.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    # Search area
    area = p.add_argument_group("Search area")
    area.add_argument("--lat", type=float, default=config.SEARCH_LAT,
                      help="Centre latitude (decimal degrees)")
    area.add_argument("--lon", type=float, default=config.SEARCH_LON,
                      help="Centre longitude (decimal degrees)")
    area.add_argument("--radius", type=float, default=config.SEARCH_RADIUS_KM,
                      help="Search radius (km)")
    area.add_argument("--type", dest="activity_type",
                      default=config.SEARCH_ACTIVITY_TYPE,
                      choices=["riding", "running"],
                      help="Activity type")

    # Segment filters
    filt = p.add_argument_group("Segment filters")
    filt.add_argument("--min-dist", type=float, default=config.MIN_SEGMENT_DIST_M,
                      help="Minimum segment distance (m)")
    filt.add_argument("--max-dist", type=float, default=config.MAX_SEGMENT_DIST_M,
                      help="Maximum segment distance (m)")
    filt.add_argument("--climbs", dest="climbs_only",
                      action="store_true", default=config.CLIMBS_ONLY,
                      help="Only include segments with positive avg grade")
    filt.add_argument("--no-climbs", dest="climbs_only", action="store_false",
                      help="Include flat/descending segments too")
    filt.add_argument("--min-grade", type=float, default=config.MIN_AVG_GRADE_PCT,
                      help="Minimum avg grade %% (if --climbs)")
    filt.add_argument("--beat-by", type=float, default=config.TARGET_BEAT_BY_S,
                      help="Seconds faster than KOM to target")

    # Rider power
    power = p.add_argument_group("Rider power")
    power.add_argument("--ftp", type=float, default=config.FTP_W,
                       help="FTP in Watts")
    power.add_argument("--cp", type=float, default=None,
                       help="Critical Power (W). Default: FTP × 1.02")
    power.add_argument("--wprime", type=float, default=None,
                       help="W-prime (J). Default: FTP × 75")
    power.add_argument("--sprint", type=float, default=None,
                       help="Sprint peak power (W). Default: FTP × 5")

    # Bike/environment
    bike = p.add_argument_group("Bike & environment")
    bike.add_argument("--mass", type=float, default=config.MASS_KG,
                      help="Total mass (kg)")
    bike.add_argument("--crr", type=float, default=config.CRR,
                      help="Rolling resistance Crr")
    bike.add_argument("--cda", type=float, default=config.CDA,
                      help="Drag area CdA (m²)")
    bike.add_argument("--rho", type=float, default=config.RHO,
                      help="Air density (kg/m³)")
    bike.add_argument("--wind", type=float, default=config.WIND_MS,
                      help="Wind speed m/s (positive=headwind)")
    bike.add_argument("--wind-dir", type=float, default=config.WIND_DIRECTION_DEG,
                      help="Wind direction relative to travel (degrees)")
    bike.add_argument("--driveeff", type=float, default=config.DRIVETRAIN_EFF,
                      help="Drivetrain efficiency (0-1)")

    # Misc
    misc = p.add_argument_group("Misc")
    misc.add_argument("--resolution", choices=["low", "medium", "high"],
                      default=config.STREAM_RESOLUTION,
                      help="Elevation stream resolution")
    misc.add_argument("--min-section", type=float, default=config.MIN_SECTION_M,
                      help="Min section length (m) for per-section analysis")
    misc.add_argument("--no-cache", action="store_true",
                      help="Ignore cached segment data and re-fetch everything")
    misc.add_argument("--show-all", action="store_true",
                      help="Also show the top 10 closest-but-infeasible segments")
    misc.add_argument("--api-pause", type=float, default=config.API_PAUSE_S,
                      help="Seconds to pause between segment API calls")

    # Outputs
    out = p.add_argument_group("Output files")
    out.add_argument("--output-dir", default=config.OUTPUT_DIR,
                     help="Directory for all output files (created if absent)")
    out.add_argument("--results-csv", default=None, metavar="FILENAME",
                     help="Override results CSV filename (default from config)")
    out.add_argument("--run-log", default=None, metavar="FILENAME",
                     help="Override run log filename (default from config)")
    out.add_argument("--curve-csv", default=None, metavar="FILENAME",
                     help="Override power curve CSV filename (default from config)")
    out.add_argument("--curve-png", default=None, metavar="FILENAME",
                     help="Override power curve PNG filename (default from config)")
    return p


def main() -> None:
    # Ensure UTF-8 output on Windows terminals
    if sys.stdout.encoding and sys.stdout.encoding.lower() not in ("utf-8", "utf8"):
        import io
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

    args = build_parser().parse_args()

    run_kom_finder(
        centre_lat=args.lat,
        centre_lon=args.lon,
        radius_km=args.radius,
        activity_type=args.activity_type,
        ftp_w=args.ftp,
        cp_w=args.cp,
        w_prime_j=args.wprime,
        sprint_w=args.sprint,
        mass_kg=args.mass,
        crr=args.crr,
        cda=args.cda,
        rho=args.rho,
        wind_ms=args.wind,
        wind_dir_deg=args.wind_dir,
        drivetrain_eff=args.driveeff,
        g=config.G,
        beat_by_s=args.beat_by,
        min_dist_m=args.min_dist,
        max_dist_m=args.max_dist,
        climbs_only=args.climbs_only,
        min_grade_pct=args.min_grade,
        stream_resolution=args.resolution,
        min_section_m=args.min_section,
        cache_file=config.SEGMENT_CACHE_FILE,
        no_cache=args.no_cache,
        show_all=args.show_all,
        api_pause_s=args.api_pause,
        output_dir=args.output_dir,
        results_csv=args.results_csv,
        run_log_csv=args.run_log,
        curve_csv=args.curve_csv,
        curve_png=args.curve_png,
    )


if __name__ == "__main__":
    main()
