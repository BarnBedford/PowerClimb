#!/usr/bin/env python3
"""
power_curve.py — Rider power-duration curve and zone model.

Based on the Critical Power / W-prime (W') two-parameter model:

    P(t) = CP + W' / t

Where:
    CP  = Critical Power (W)  — the asymptote; sustainable "forever" aerobically
    W'  = Anaerobic work capacity (J) — the finite fuel tank above CP

Both parameters are derived from FTP if not supplied explicitly.

Can be used as a standalone script to print the rider's power profile,
or imported by other scripts:

    from power_curve import RiderPowerCurve
    curve = RiderPowerCurve.from_config()
    max_watts = curve.max_power_for_duration(180)   # 3-minute max power

Usage as a script:
    python power_curve.py                   # uses config.py values
    python power_curve.py --ftp 280         # override FTP
    python power_curve.py --ftp 280 --wprime 20000 --sprint 1100
    python power_curve.py --plot            # show matplotlib chart (if installed)
"""

from __future__ import annotations

import argparse
import csv
import math
import os
import sys
from dataclasses import dataclass, field
from typing import Optional

import config

# ---------------------------------------------------------------------------
# Model
# ---------------------------------------------------------------------------

# Standard W-prime estimation coefficients.
# W' ≈ FTP * k  where k ≈ 75 gives sensible mid-range values.
# Alternatively derived as (5-min power − CP) * 300 s ≈ (FTP*1.12 − FTP*1.02)*300 ≈ FTP*30
_W_PRIME_FACTOR = 75.0  # J per watt of FTP — conservative default

# CP is typically ~102% of FTP for trained riders.
_CP_FTP_RATIO = 1.02

# Sprint peak defaults to 5× FTP (typical trained road cyclist).
_SPRINT_FTP_RATIO = 5.0

# Shortest meaningful duration to model (seconds).
_MIN_DURATION_S = 1.0

# ---------------------------------------------------------------------------
# Duration brackets used in the table and feasibility check.
# These are the "standard" reference durations in cycling power analysis.
# ---------------------------------------------------------------------------
REFERENCE_DURATIONS_S = [
    1, 5, 10, 15, 30,          # sprint / neuromuscular
    60, 120, 180, 300,         # anaerobic / VO2max
    600, 1200, 1800,           # threshold territory
    2700, 3600, 5400, 7200,    # long endurance
]

REFERENCE_LABELS = {
    1:    "1 s",   5:    "5 s",   10:   "10 s",  15:   "15 s",  30:   "30 s",
    60:   "1 min", 120:  "2 min", 180:  "3 min", 300:  "5 min",
    600:  "10 min",1200: "20 min",1800: "30 min",
    2700: "45 min",3600: "60 min",5400: "90 min",7200: "2 hr",
}


@dataclass
class PowerZone:
    name: str
    watts_low: float
    watts_high: float
    ftp_low: float
    ftp_high: float

    def contains(self, power_w: float) -> bool:
        return self.watts_low <= power_w < self.watts_high


@dataclass
class RiderPowerCurve:
    """
    Two-parameter CP/W' power-duration model with optional sprint cap.

    Attributes
    ----------
    ftp_w       : Functional Threshold Power (W)
    cp_w        : Critical Power (W) — aerobic ceiling
    w_prime_j   : Anaerobic work capacity (J)
    sprint_peak_w : Neuromuscular peak sprint power (W) — caps very short efforts
    zones       : List of PowerZone objects derived from config
    """

    ftp_w: float
    cp_w: float
    w_prime_j: float
    sprint_peak_w: float
    zones: list[PowerZone] = field(default_factory=list)

    # ------------------------------------------------------------------
    # Construction helpers
    # ------------------------------------------------------------------

    @classmethod
    def from_config(cls) -> "RiderPowerCurve":
        """Build a RiderPowerCurve from values in config.py."""
        return cls.from_ftp(
            ftp_w=config.FTP_W,
            cp_w=config.CP_W,
            w_prime_j=config.W_PRIME_J,
            sprint_peak_w=config.SPRINT_PEAK_W,
        )

    @classmethod
    def from_ftp(
        cls,
        ftp_w: float,
        cp_w: Optional[float] = None,
        w_prime_j: Optional[float] = None,
        sprint_peak_w: Optional[float] = None,
    ) -> "RiderPowerCurve":
        """
        Derive all curve parameters from FTP, filling in defaults for anything
        not supplied explicitly.
        """
        if ftp_w <= 0:
            raise ValueError(f"FTP must be positive, got {ftp_w}")

        cp = cp_w if cp_w is not None else ftp_w * _CP_FTP_RATIO
        wprime = w_prime_j if w_prime_j is not None else ftp_w * _W_PRIME_FACTOR
        sprint = sprint_peak_w if sprint_peak_w is not None else ftp_w * _SPRINT_FTP_RATIO

        # Build zones from config
        zones = []
        for z in config.POWER_ZONES:
            zones.append(PowerZone(
                name=z["name"],
                watts_low=z["ftp_low"] * ftp_w,
                watts_high=z["ftp_high"] * ftp_w,
                ftp_low=z["ftp_low"],
                ftp_high=z["ftp_high"],
            ))

        return cls(
            ftp_w=ftp_w,
            cp_w=cp,
            w_prime_j=wprime,
            sprint_peak_w=sprint,
            zones=zones,
        )

    # ------------------------------------------------------------------
    # Core model
    # ------------------------------------------------------------------

    def max_power_for_duration(self, duration_s: float) -> float:
        """
        Return the maximum average power (W) sustainable for `duration_s` seconds.

        Uses the CP/W' equation:
            P(t) = CP + W' / t

        Capped at sprint_peak_w for very short durations.
        For durations where the model would exceed the sprint cap, the cap applies.
        """
        if duration_s < _MIN_DURATION_S:
            return self.sprint_peak_w
        p = self.cp_w + self.w_prime_j / duration_s
        return min(p, self.sprint_peak_w)

    def duration_at_power(self, power_w: float) -> Optional[float]:
        """
        Return the maximum duration (seconds) the rider can hold `power_w`.

        Inverts  P = CP + W'/t  →  t = W' / (P - CP)

        Returns None if power_w <= CP (sustainable indefinitely in the model),
        or if power_w > sprint_peak_w (impossible).
        """
        if power_w > self.sprint_peak_w:
            return None  # exceeds sprint cap — not achievable
        if power_w <= self.cp_w:
            return None  # sustainable indefinitely (return None = no limit)
        return self.w_prime_j / (power_w - self.cp_w)

    def can_sustain(self, power_w: float, duration_s: float) -> bool:
        """
        Return True if the rider can produce at least `power_w` for `duration_s`.
        """
        return self.max_power_for_duration(duration_s) >= power_w

    def zone_for_power(self, power_w: float) -> Optional[PowerZone]:
        """Return the power zone that contains `power_w`, or None."""
        for z in self.zones:
            if z.contains(power_w):
                return z
        # Above all defined zones (shouldn't happen with zone 7 ceiling of 999×FTP)
        return self.zones[-1] if self.zones else None

    def w_prime_remaining(self, power_w: float, duration_s: float) -> float:
        """
        W' balance after riding at `power_w` for `duration_s`.
        Positive = remaining capacity; negative = depleted (not achievable).
        """
        if power_w <= self.cp_w:
            return self.w_prime_j  # no depletion at or below CP
        spent = (power_w - self.cp_w) * duration_s
        return self.w_prime_j - spent

    # ------------------------------------------------------------------
    # Reporting helpers
    # ------------------------------------------------------------------

    def summary(self) -> str:
        lines = [
            "Rider Power Profile",
            "=" * 40,
            f"  FTP          : {self.ftp_w:.0f} W",
            f"  Critical Power: {self.cp_w:.0f} W  ({self.cp_w/self.ftp_w*100:.1f}% FTP)",
            f"  W-prime (W') : {self.w_prime_j:.0f} J",
            f"  Sprint peak  : {self.sprint_peak_w:.0f} W  ({self.sprint_peak_w/self.ftp_w*100:.0f}% FTP)",
        ]
        return "\n".join(lines)

    def zone_table(self) -> str:
        lines = [
            "",
            "Power Zones",
            f"  {'Zone':<22} {'Low':>6} {'High':>6} {'% FTP low':>10} {'% FTP high':>11}",
            f"  {'-'*22} {'-'*6} {'-'*6} {'-'*10} {'-'*11}",
        ]
        for z in self.zones:
            hi = f"{z.watts_high:.0f}" if z.watts_high < 9000 else "  max"
            lines.append(
                f"  {z.name:<22} {z.watts_low:>6.0f} {hi:>6} "
                f"{z.ftp_low*100:>9.0f}% {z.ftp_high*100:>10.0f}%"
            )
        return "\n".join(lines)

    def duration_table(self) -> str:
        wprime_hdr = "W' remaining"
        lines = [
            "",
            "Power-Duration Curve",
            f"  {'Duration':<10} {'Max Power':>10} {'W/kg*':>8} {'Zone':<24} {wprime_hdr:>14}",
            f"  {'-'*10} {'-'*10} {'-'*8} {'-'*24} {'-'*14}",
        ]
        # Use a placeholder mass for W/kg — actual mass not stored on curve
        # (caller can compute; we skip it here unless passed)
        for t in REFERENCE_DURATIONS_S:
            p = self.max_power_for_duration(t)
            zone = self.zone_for_power(p)
            zone_name = zone.name if zone else "—"
            wprime_bal = self.w_prime_remaining(p, t)
            wprime_str = f"{wprime_bal:.0f} J" if wprime_bal >= 0 else "depleted"
            label = REFERENCE_LABELS.get(t, f"{t}s")
            lines.append(
                f"  {label:<10} {p:>9.0f}W {'':>8} {zone_name:<24} {wprime_str:>14}"
            )
        lines.append(
            "\n  * W/kg not shown here — divide by rider mass from config."
        )
        return "\n".join(lines)

    def full_report(self, mass_kg: Optional[float] = None) -> str:
        lines = [self.summary()]

        if mass_kg and mass_kg > 0:
            lines.append(f"  Mass         : {mass_kg:.1f} kg")
            lines.append(f"  FTP W/kg     : {self.ftp_w/mass_kg:.2f} W/kg")
            lines.append(f"  CP  W/kg     : {self.cp_w/mass_kg:.2f} W/kg")

        lines.append(self.zone_table())
        lines.append("")
        lines.append("Power-Duration Curve")
        wprime_hdr = "W' remaining"
        lines.append(
            f"  {'Duration':<10} {'Max Power':>10}"
            + (f" {'W/kg':>7}" if mass_kg else "")
            + f" {'Zone':<24} {wprime_hdr:>14}"
        )
        sep = (
            f"  {'-'*10} {'-'*10}"
            + (f" {'-'*7}" if mass_kg else "")
            + f" {'-'*24} {'-'*14}"
        )
        lines.append(sep)

        for t in REFERENCE_DURATIONS_S:
            p = self.max_power_for_duration(t)
            zone = self.zone_for_power(p)
            zone_name = zone.name if zone else "—"
            wprime_bal = self.w_prime_remaining(p, t)
            wprime_str = f"{wprime_bal:>8.0f} J" if wprime_bal >= 0 else "  depleted"
            label = REFERENCE_LABELS.get(t, f"{t}s")
            wkg = f" {p/mass_kg:>6.2f}" if mass_kg else ""
            lines.append(
                f"  {label:<10} {p:>9.0f}W{wkg} {zone_name:<24} {wprime_str:>14}"
            )

        lines.append("")
        return "\n".join(lines)

    def plot(self, mass_kg: Optional[float] = None) -> None:
        """
        Plot the power-duration curve using matplotlib.
        Raises ImportError if matplotlib is not installed.
        """
        try:
            import matplotlib.pyplot as plt
            import numpy as np
        except ImportError:
            raise ImportError(
                "matplotlib and numpy are required for plotting.\n"
                "Install with:  pip install matplotlib numpy"
            )

        durations = np.logspace(0, math.log10(7200), 500)  # 1 s to 2 hrs
        powers = np.array([self.max_power_for_duration(t) for t in durations])

        fig, ax = plt.subplots(figsize=(10, 6))

        # Zone shading
        zone_colours = [
            "#d0eaff", "#a8d5a2", "#ffe599", "#ffb347",
            "#ff7f7f", "#c77dff", "#7b2d8b",
        ]
        for i, z in enumerate(self.zones):
            colour = zone_colours[i % len(zone_colours)]
            ax.axhspan(z.watts_low, min(z.watts_high, self.sprint_peak_w * 1.05),
                       alpha=0.18, color=colour, label=z.name)

        # Power curve
        ax.semilogx(durations, powers, "b-", linewidth=2.5, label="Power curve (CP/W′)")

        # Reference markers
        ref_t = [t for t in REFERENCE_DURATIONS_S if t <= 7200]
        ref_p = [self.max_power_for_duration(t) for t in ref_t]
        ax.scatter(ref_t, ref_p, color="navy", zorder=5, s=40)

        # FTP line
        ax.axhline(self.ftp_w, color="red", linestyle="--", linewidth=1.2,
                   label=f"FTP  {self.ftp_w:.0f} W")
        ax.axhline(self.cp_w, color="orange", linestyle=":", linewidth=1.2,
                   label=f"CP   {self.cp_w:.0f} W")

        # Axis formatting
        ax.set_xlabel("Duration (seconds, log scale)", fontsize=12)
        ax.set_ylabel(f"Max power (W)" + (f"   [W/kg = power / {mass_kg} kg]" if mass_kg else ""),
                      fontsize=12)
        ax.set_title(
            f"Power-Duration Curve\n"
            f"FTP {self.ftp_w:.0f} W | CP {self.cp_w:.0f} W | "
            f"W′ {self.w_prime_j:.0f} J | Sprint {self.sprint_peak_w:.0f} W",
            fontsize=13,
        )

        # Secondary x-axis with human-readable labels
        tick_positions = [1, 5, 30, 60, 300, 600, 1800, 3600, 7200]
        tick_labels = ["1s", "5s", "30s", "1m", "5m", "10m", "30m", "1h", "2h"]
        ax.set_xticks(tick_positions)
        ax.set_xticklabels(tick_labels)

        # Second y-axis for W/kg if mass provided
        if mass_kg and mass_kg > 0:
            ax2 = ax.twinx()
            ax2.set_ylim(ax.get_ylim()[0] / mass_kg, ax.get_ylim()[1] / mass_kg)
            ax2.set_ylabel("W/kg", fontsize=12)

        ax.legend(loc="upper right", fontsize=9, framealpha=0.8)
        ax.grid(True, which="both", linestyle=":", alpha=0.4)
        ax.set_xlim(1, 7200)
        ax.set_ylim(bottom=0)
        plt.tight_layout()
        plt.show()

    # ------------------------------------------------------------------
    # File-saving helpers (importable by kom_finder without needing a
    # separate power-curve run first)
    # ------------------------------------------------------------------

    def save_csv(
        self,
        output_dir: str,
        filename: str,
        mass_kg: Optional[float] = None,
    ) -> str:
        """
        Save the power-duration curve to a CSV file.

        Columns: duration_s, duration_label, max_power_w, wkg (if mass given),
                 zone_name, wprime_remaining_j.

        Returns the path of the written file.
        """
        os.makedirs(output_dir, exist_ok=True)
        path = os.path.join(output_dir, filename)
        with open(path, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            header = ["duration_s", "duration_label", "max_power_w"]
            if mass_kg:
                header.append("wkg")
            header += ["zone_name", "wprime_remaining_j",
                       "ftp_w", "cp_w", "w_prime_j", "sprint_peak_w"]
            writer.writerow(header)
            for t in REFERENCE_DURATIONS_S:
                p = self.max_power_for_duration(t)
                zone = self.zone_for_power(p)
                wprime_bal = self.w_prime_remaining(p, t)
                label = REFERENCE_LABELS.get(t, f"{t}s")
                row = [t, label, f"{p:.1f}"]
                if mass_kg:
                    row.append(f"{p / mass_kg:.3f}")
                row += [
                    zone.name if zone else "",
                    f"{wprime_bal:.0f}",
                    f"{self.ftp_w:.1f}",
                    f"{self.cp_w:.1f}",
                    f"{self.w_prime_j:.0f}",
                    f"{self.sprint_peak_w:.1f}",
                ]
                writer.writerow(row)
        return path

    def save_png(
        self,
        output_dir: str,
        filename: str,
        mass_kg: Optional[float] = None,
        dpi: int = 150,
    ) -> str:
        """
        Save the power-duration chart to a PNG file (requires matplotlib + numpy).

        Returns the path of the written file.
        Raises ImportError if matplotlib / numpy are not installed.
        """
        try:
            import matplotlib
            matplotlib.use("Agg")   # non-interactive backend — safe for file output
            import matplotlib.pyplot as plt
            import numpy as np
        except ImportError:
            raise ImportError(
                "matplotlib and numpy are required for PNG output.\n"
                "Install with:  uv sync --extra plot"
            )

        os.makedirs(output_dir, exist_ok=True)
        path = os.path.join(output_dir, filename)

        durations = np.logspace(0, math.log10(7200), 500)
        powers = np.array([self.max_power_for_duration(t) for t in durations])

        fig, ax = plt.subplots(figsize=(10, 6))

        zone_colours = [
            "#d0eaff", "#a8d5a2", "#ffe599", "#ffb347",
            "#ff7f7f", "#c77dff", "#7b2d8b",
        ]
        for i, z in enumerate(self.zones):
            colour = zone_colours[i % len(zone_colours)]
            ax.axhspan(z.watts_low, min(z.watts_high, self.sprint_peak_w * 1.05),
                       alpha=0.18, color=colour, label=z.name)

        ax.semilogx(durations, powers, "b-", linewidth=2.5, label="Power curve (CP/W')")

        ref_t = [t for t in REFERENCE_DURATIONS_S if t <= 7200]
        ref_p = [self.max_power_for_duration(t) for t in ref_t]
        ax.scatter(ref_t, ref_p, color="navy", zorder=5, s=40)

        ax.axhline(self.ftp_w, color="red", linestyle="--", linewidth=1.2,
                   label=f"FTP  {self.ftp_w:.0f} W")
        ax.axhline(self.cp_w, color="orange", linestyle=":", linewidth=1.2,
                   label=f"CP   {self.cp_w:.0f} W")

        ax.set_xlabel("Duration (seconds, log scale)", fontsize=12)
        ax.set_ylabel(
            "Max power (W)" + (f"   [W/kg = power / {mass_kg} kg]" if mass_kg else ""),
            fontsize=12,
        )
        ax.set_title(
            f"Power-Duration Curve\n"
            f"FTP {self.ftp_w:.0f} W | CP {self.cp_w:.0f} W | "
            f"W' {self.w_prime_j:.0f} J | Sprint {self.sprint_peak_w:.0f} W",
            fontsize=13,
        )

        tick_positions = [1, 5, 30, 60, 300, 600, 1800, 3600, 7200]
        tick_labels = ["1s", "5s", "30s", "1m", "5m", "10m", "30m", "1h", "2h"]
        ax.set_xticks(tick_positions)
        ax.set_xticklabels(tick_labels)

        if mass_kg and mass_kg > 0:
            ax2 = ax.twinx()
            ax2.set_ylim(ax.get_ylim()[0] / mass_kg, ax.get_ylim()[1] / mass_kg)
            ax2.set_ylabel("W/kg", fontsize=12)

        ax.legend(loc="upper right", fontsize=9, framealpha=0.8)
        ax.grid(True, which="both", linestyle=":", alpha=0.4)
        ax.set_xlim(1, 7200)
        ax.set_ylim(bottom=0)
        plt.tight_layout()
        plt.savefig(path, dpi=dpi)
        plt.close(fig)
        return path


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Display rider power-duration curve from FTP.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--ftp", type=float, default=config.FTP_W,
                   help="Functional Threshold Power (W)")
    p.add_argument("--cp", type=float, default=None,
                   help="Critical Power (W). Default: FTP × 1.02")
    p.add_argument("--wprime", type=float, default=None,
                   help="W-prime anaerobic capacity (J). Default: FTP × 75")
    p.add_argument("--sprint", type=float, default=None,
                   help="Sprint peak power (W). Default: FTP × 5")
    p.add_argument("--mass", type=float, default=config.MASS_KG,
                   help="Rider mass (kg) for W/kg column")
    p.add_argument("--duration", type=float, default=None,
                   help="Query max power for a specific duration (seconds)")
    p.add_argument("--power", type=float, default=None,
                   help="Query max duration sustainable at a specific power (W)")
    p.add_argument("--plot", action="store_true",
                   help="Show matplotlib power-duration chart")
    p.add_argument("--save", action="store_true",
                   help="Save curve CSV and PNG to --output-dir")
    p.add_argument("--output-dir", default=config.OUTPUT_DIR,
                   help="Directory for saved output files")
    p.add_argument("--curve-csv", default=config.CURVE_CSV, metavar="FILENAME",
                   help="Filename for saved curve CSV")
    p.add_argument("--curve-png", default=config.CURVE_PNG, metavar="FILENAME",
                   help="Filename for saved curve PNG")
    return p


def main() -> None:
    # Ensure UTF-8 output on Windows terminals (cp1252 can't encode symbols used in tables)
    if sys.stdout.encoding and sys.stdout.encoding.lower() not in ("utf-8", "utf8"):
        import io
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

    args = build_parser().parse_args()

    curve = RiderPowerCurve.from_ftp(
        ftp_w=args.ftp,
        cp_w=args.cp,
        w_prime_j=args.wprime,
        sprint_peak_w=args.sprint,
    )

    print(curve.full_report(mass_kg=args.mass))

    # Single-query modes
    if args.duration is not None:
        p = curve.max_power_for_duration(args.duration)
        z = curve.zone_for_power(p)
        print(f"Max power for {args.duration:.0f}s : {p:.0f} W  "
              f"({p/args.mass:.2f} W/kg)  [{z.name if z else '?'}]")

    if args.power is not None:
        d = curve.duration_at_power(args.power)
        if d is None:
            if args.power <= curve.cp_w:
                print(f"{args.power:.0f} W is at or below CP — sustainable indefinitely.")
            else:
                print(f"{args.power:.0f} W exceeds sprint peak — not achievable.")
        else:
            mins, secs = divmod(int(d), 60)
            print(f"Max duration at {args.power:.0f} W : {mins}:{secs:02d}  ({d:.0f} s)")

    if args.plot:
        curve.plot(mass_kg=args.mass)

    if args.save:
        p = curve.save_csv(args.output_dir, args.curve_csv, mass_kg=args.mass)
        print(f"  Curve CSV  : {p}")
        try:
            p = curve.save_png(args.output_dir, args.curve_png, mass_kg=args.mass)
            print(f"  Curve PNG  : {p}")
        except ImportError:
            print("  Curve PNG  : skipped (uv sync --extra plot to enable)")


if __name__ == "__main__":
    main()
