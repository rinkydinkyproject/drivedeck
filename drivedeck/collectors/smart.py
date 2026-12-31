"""SMART & Helium telemetry collector (non-root friendly + live smartctl support)."""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

from .system import run_cmd

# In-memory cache of on-demand live smartctl runs (dev -> (ts, parsed, raw))
_LIVE_SMART_CACHE: dict[str, tuple[float, dict[str, Any], str]] = {}


def parse_smartctl_output(out: str) -> dict[str, Any]:
    """Parse SATA, SAS, and NVMe smartctl -H -A output including Helium Level (ID 22 & SAS)."""
    info: dict[str, Any] = {
        "health": "UNKNOWN",
        "reallocated": 0,
        "pending": 0,
        "uncorrectable": 0,
        "crc": 0,
        "spin_retry_fail": False,
        "helium": None,
        "helium_thresh": None,
        "helium_fail": False,
        "temp": None,
        "power_on_hours": None,
        "sas_grown": 0,
        "sas_uncorr": 0,
        "nvme_wear_pct": None,
        "nvme_media_errors": 0,
        "attributes": [],
    }

    m = re.search(r"overall-health self-assessment test result:\s*(.+)", out, re.I)
    if m:
        info["health"] = m.group(1).strip().upper()
    else:
        m2 = re.search(r"SMART Health Status:\s*(.+)", out, re.I)
        if m2:
            info["health"] = m2.group(1).strip().upper()

    for line in out.splitlines():
        s = line.strip()
        parts = s.split()
        # SATA SMART attribute row
        if len(parts) >= 10 and parts[0].isdigit():
            attr_id = int(parts[0])
            attr_name = parts[1]
            val_str = parts[3]
            worst_str = parts[4]
            thresh_str = parts[5]
            when_failed = parts[8]
            raw_tok = parts[9]
            mnum = re.match(r"^(\d+)", raw_tok)
            raw_val = int(mnum.group(1)) if mnum else 0

            info["attributes"].append({
                "id": attr_id,
                "name": attr_name,
                "value": val_str,
                "worst": worst_str,
                "thresh": thresh_str,
                "when_failed": when_failed,
                "raw": " ".join(parts[9:]),
            })

            if attr_id == 5:
                info["reallocated"] = raw_val
            elif attr_id == 9 and info["power_on_hours"] is None:
                info["power_on_hours"] = raw_val
            elif attr_id == 197:
                info["pending"] = raw_val
            elif attr_id == 198:
                info["uncorrectable"] = raw_val
            elif attr_id == 199:
                info["crc"] = raw_val
            elif attr_id == 10 and when_failed != "-":
                info["spin_retry_fail"] = True
            elif attr_id == 22 and "helium" in attr_name.lower():
                if val_str.isdigit():
                    info["helium"] = int(val_str)
                if thresh_str.isdigit():
                    info["helium_thresh"] = int(thresh_str)
                if when_failed != "-":
                    info["helium_fail"] = True
            elif attr_id in (194, 190) and info["temp"] is None:
                if 5 <= raw_val <= 95:
                    info["temp"] = raw_val

        # SAS / NVMe lines
        mt = re.search(r"(?:Current Drive Temperature|Temperature):\s*(\d+)\s*(?:C|Celsius)", s, re.I)
        if mt and info["temp"] is None:
            info["temp"] = int(mt.group(1))
        mh = re.search(r"(?:Current\s+)?Helium\s+Level:\s*(\d+)", s, re.I)
        if mh and info["helium"] is None:
            info["helium"] = int(mh.group(1))
        mg = re.search(r"Elements in grown defect list:\s*(\d+)", s, re.I)
        if mg:
            info["sas_grown"] = int(mg.group(1))
        if s.lower().startswith(("read:", "write:")):
            toks = s.split()
            if len(toks) >= 8 and toks[-1].isdigit():
                info["sas_uncorr"] += int(toks[-1])
        mw = re.search(r"Percentage Used:\s*(\d+)%", s, re.I)
        if mw:
            info["nvme_wear_pct"] = int(mw.group(1))
        mme = re.search(r"Media and Data Integrity Errors:\s*([\d,]+)", s, re.I)
        if mme:
            info["nvme_media_errors"] = int(mme.group(1).replace(",", ""))
        mpoh = re.search(r"Power On Hours:\s*([\d,]+)", s, re.I)
        if mpoh and info["power_on_hours"] is None:
            info["power_on_hours"] = int(mpoh.group(1).replace(",", ""))

    return info


def load_health_monitor_smart(state_path: str) -> dict[str, dict[str, Any]]:
    """Read cached SMART+Helium telemetry from mfs-health-monitor state.json (world-readable)."""
    p = Path(state_path)
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text())
        return data.get("smart", {}) if isinstance(data, dict) else {}
    except Exception:
        return {}


def query_smart_live(dev_path: str, max_age_sec: float = 120.0, force: bool = False) -> tuple[dict[str, Any] | None, str]:
    """Run smartctl directly when permitted (root or disk capability)."""
    now = time.time()
    cached = _LIVE_SMART_CACHE.get(dev_path)
    if cached and not force and (now - cached[0]) < max_age_sec:
        return cached[1], cached[2]

    if os.geteuid() != 0:
        return None, ""

    rc, out = run_cmd(["smartctl", "-H", "-A", "-i", dev_path], timeout=20)
    if "Permission denied" in out or rc == 124:
        return None, out
    parsed = parse_smartctl_output(out)
    _LIVE_SMART_CACHE[dev_path] = (now, parsed, out)
    return parsed, out


def cache_smart_result(dev_path: str, raw_out: str) -> dict[str, Any]:
    """Store smartctl output returned by privileged helper into cache."""
    parsed = parse_smartctl_output(raw_out)
    _LIVE_SMART_CACHE[dev_path] = (time.time(), parsed, raw_out)
    return parsed


def get_cached_smart(dev_path: str) -> tuple[dict[str, Any] | None, str]:
    entry = _LIVE_SMART_CACHE.get(dev_path)
    if entry:
        return entry[1], entry[2]
    return None, ""


def evaluate_drive_health(
    smart: dict[str, Any] | None,
    mfs_disk: dict[str, Any] | None,
    cfg: dict[str, Any],
) -> tuple[str, list[str]]:
    """Classify overall drive status: 'ok' | 'warning' | 'critical' | 'unknown' with reasons."""
    reasons: list[str] = []
    level = "ok"

    def escalate(new_lvl: str, msg: str) -> None:
        nonlocal level
        order = {"unknown": 0, "ok": 1, "warning": 2, "critical": 3}
        reasons.append(msg)
        if order[new_lvl] > order[level]:
            level = new_lvl

    if mfs_disk:
        status_l = (mfs_disk.get("status") or "").lower()
        if "damaged" in status_l:
            escalate("critical", f"MooseFS status: {mfs_disk.get('status')}")
        elif "removal" in status_l or "not ready" in status_l:
            escalate("warning", f"Evacuating ({mfs_disk.get('status')})")
        elif "error" in status_l:
            escalate("warning", f"MooseFS disk error logged ({mfs_disk.get('last_error', '')})")

    if not smart:
        if level == "ok":
            return "unknown", ["SMART not polled yet (click Refresh SMART or run as root)"]
        return level, reasons

    health = (smart.get("health") or "UNKNOWN").upper()
    if health not in ("PASSED", "OK", "UNKNOWN"):
        escalate("critical", f"SMART overall-health: {health}")
    if smart.get("spin_retry_fail"):
        escalate("critical", "Spin_Retry_Count FAILING_NOW")

    temp = smart.get("temp")
    if temp is not None:
        if temp >= int(cfg.get("temp_crit_c", 60)):
            escalate("critical", f"Temp CRITICAL: {temp}C")
        elif temp >= int(cfg.get("temp_warn_c", 52)):
            escalate("warning", f"Temp HIGH: {temp}C")

    helium = smart.get("helium")
    h_thresh = smart.get("helium_thresh")
    if helium is not None:
        near_thresh = h_thresh is not None and helium <= (h_thresh + 10)
        if smart.get("helium_fail") or helium <= int(cfg.get("helium_crit", 50)) or near_thresh:
            escalate("critical", f"Helium CRITICAL: {helium}% (thresh {h_thresh or 25})")
        elif helium <= int(cfg.get("helium_warn", 95)):
            escalate("warning", f"Helium LOW: {helium}% (healthy=100%)")

    for field, label in (
        ("pending", "Pending sectors"),
        ("uncorrectable", "Uncorrectable sectors"),
        ("sas_uncorr", "SAS uncorrected errors"),
        ("nvme_media_errors", "NVMe media errors"),
    ):
        val = int(smart.get(field) or 0)
        if val > 0:
            escalate("warning", f"{label}: {val}")

    realloc = int(smart.get("reallocated") or 0)
    if realloc > 0:
        escalate("warning", f"Reallocated sectors: {realloc}")

    sas_grown = int(smart.get("sas_grown") or 0)
    if sas_grown > 0:
        escalate("warning", f"SAS grown defects: {sas_grown}")

    return level, reasons
