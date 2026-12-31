"""Universal Linux block device, I/O rate, mount, and SAS topology collectors."""

from __future__ import annotations

import glob
import json
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any

# Previous /sys/block/<dev>/stat snapshot for real-time MB/s and IOPS calculation
_PREV_IO: dict[str, tuple[float, int, int, int, int]] = {}


def run_cmd(cmd: list[str], timeout: int = 12) -> tuple[int, str]:
    try:
        p = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=timeout,
        )
        return p.returncode, p.stdout
    except Exception as exc:
        return 124, str(exc)


def _read_text(path: Path | str, default: str = "") -> str:
    try:
        return Path(path).read_text(errors="ignore").strip()
    except Exception:
        return default


def _read_int(path: Path | str, default: int = 0) -> int:
    try:
        return int(Path(path).read_text(errors="ignore").strip())
    except Exception:
        return default


def collect_by_id_map() -> dict[str, list[str]]:
    """Map base device name (e.g. 'sdbg') -> sorted list of /dev/disk/by-id names."""
    by_dev: dict[str, list[str]] = {}
    base = Path("/dev/disk/by-id")
    if not base.is_dir():
        return by_dev
    for entry in sorted(base.iterdir()):
        name = entry.name
        if "-part" in name:
            continue
        try:
            target = os.path.basename(os.path.realpath(entry))
            by_dev.setdefault(target, []).append(name)
        except Exception:
            continue
    return by_dev


def pick_preferred_by_id(links: list[str]) -> str:
    """Match established naming convention: ata-* > nvme-* > scsi-3* > scsi-* > wwn-*."""
    for prefix in ("ata-", "nvme-", "scsi-3", "scsi-", "wwn-"):
        for link in links:
            if link.startswith(prefix) and not link.startswith("nvme-eui."):
                return link
    return links[0] if links else ""


def suggest_mount_name(by_id: str, serial: str, dev_name: str) -> str:
    """Generate clean stable mount/ID name (preserves ata-*, appends serial for scsi/wwn)."""
    clean_serial = re.sub(r"[^A-Za-z0-9_-]", "", serial or "")
    if not by_id:
        return f"disk-{dev_name}-{clean_serial}" if clean_serial else f"disk-{dev_name}"
    if not by_id.startswith("ata-") and clean_serial and clean_serial not in by_id:
        return f"{by_id}_{clean_serial}"
    return by_id


def collect_disk_io_rates() -> dict[str, dict[str, float]]:
    """Compute live per-disk read/write MB/s and IOPS from /sys/block/<dev>/stat."""
    now = time.monotonic()
    rates: dict[str, dict[str, float]] = {}
    for stat_path in glob.glob("/sys/block/*/stat"):
        dev = stat_path.split("/")[3]
        if dev.startswith(("loop", "ram", "zram", "dm-")):
            continue
        parts = _read_text(stat_path).split()
        if len(parts) < 7:
            continue
        try:
            r_ios = int(parts[0])
            r_sec = int(parts[2])
            w_ios = int(parts[4])
            w_sec = int(parts[6])
        except ValueError:
            continue
        prev = _PREV_IO.get(dev)
        _PREV_IO[dev] = (now, r_ios, r_sec, w_ios, w_sec)
        if prev is None:
            rates[dev] = {"read_mbs": 0.0, "write_mbs": 0.0, "read_iops": 0.0, "write_iops": 0.0}
            continue
        dt = max(now - prev[0], 0.1)
        dr_sec = max(r_sec - prev[2], 0)
        dw_sec = max(w_sec - prev[4], 0)
        dr_ios = max(r_ios - prev[1], 0)
        dw_ios = max(w_ios - prev[3], 0)
        rates[dev] = {
            "read_mbs": round((dr_sec * 512) / (1024 * 1024) / dt, 2),
            "write_mbs": round((dw_sec * 512) / (1024 * 1024) / dt, 2),
            "read_iops": round(dr_ios / dt, 1),
            "write_iops": round(dw_ios / dt, 1),
        }
    return rates


def collect_mounts() -> dict[str, Any]:
    """Return active mounts, mount counts per target (stacked detection), and ghost mounts."""
    rc, out = run_cmd(["findmnt", "-rn", "-o", "TARGET,SOURCE,FSTYPE,OPTIONS"])
    by_target: dict[str, list[dict[str, str]]] = {}
    by_source: dict[str, list[dict[str, str]]] = {}
    ghosts: list[dict[str, str]] = []
    stacked: list[dict[str, Any]] = []

    if rc == 0:
        for line in out.splitlines():
            parts = line.split(None, 3)
            if len(parts) < 4:
                continue
            target, source, fstype, opts = parts
            entry = {
                "target": target.rstrip("/") or "/",
                "source": source,
                "fstype": fstype,
                "options": opts,
                "rw": ",rw," in f",{opts},",
            }
            by_target.setdefault(entry["target"], []).append(entry)
            by_source.setdefault(source, []).append(entry)
            if "missing" in source.lower() or "deleted" in source.lower():
                ghosts.append(entry)

    for target, entries in by_target.items():
        if len(entries) > 1:
            stacked.append({"target": target, "layers": len(entries), "entries": entries})

    return {
        "by_target": by_target,
        "by_source": by_source,
        "ghosts": ghosts,
        "stacked": stacked,
    }


def collect_sas_topology() -> dict[str, Any]:
    """Build HBA -> Expander -> PHY -> Block device map (portable; empty if no SAS)."""
    phys: list[dict[str, Any]] = []
    dev_location: dict[str, dict[str, Any]] = {}
    expanders: dict[str, dict[str, Any]] = {}

    phy_dirs = sorted(glob.glob("/sys/class/sas_phy/phy-*"))
    if not phy_dirs:
        return {"available": False, "expanders": [], "phys": [], "dev_location": {}}

    # Map each port -> attached end devices or expanders
    port_info: dict[str, dict[str, Any]] = {}
    for port_path in sorted(glob.glob("/sys/class/sas_port/port-*")):
        pname = os.path.basename(port_path)
        dev_link = os.path.join(port_path, "device")
        real = Path(os.path.realpath(dev_link if os.path.exists(dev_link) else port_path))
        attached_exp = [p.name for p in real.glob("expander-*") if p.is_dir()]
        attached_devs: list[dict[str, str]] = []
        for ed in real.glob("end_device-*"):
            if not ed.is_dir():
                continue
            bay = _read_text(f"/sys/class/sas_device/{ed.name}/bay_identifier")
            encl = ""
            for enc_p in ed.glob("target*/*/enclosure_device:*"):
                encl = enc_p.name
                break
            for blk in ed.glob("target*/*/block/sd*"):
                if blk.is_dir():
                    attached_devs.append({
                        "dev": blk.name,
                        "end_device": ed.name,
                        "bay": bay,
                        "enclosure_slot": encl,
                    })
        port_phys = sorted(p.name for p in real.glob("phy-*"))
        port_info[pname] = {
            "phys": port_phys,
            "expanders": attached_exp,
            "devs": attached_devs,
        }

    # Build quick lookup from phy -> port entry
    phy_to_port: dict[str, dict[str, Any]] = {}
    for pname, info in port_info.items():
        for phy_name in info["phys"]:
            phy_to_port[phy_name] = {"port": pname, **info}

    for pdir in phy_dirs:
        pname = os.path.basename(pdir)
        real = os.path.realpath(pdir)
        # Identify parent expander or HBA host
        m_exp = re.search(r"(expander-\d+:\d+)", real)
        parent = m_exp.group(1) if m_exp else (re.search(r"(host\d+)", real).group(1) if re.search(r"(host\d+)", real) else "hba")
        enabled = _read_text(f"{pdir}/enable", "1") != "0"
        rate = _read_text(f"{pdir}/negotiated_linkrate", "unknown")
        dw = _read_int(f"{pdir}/invalid_dword_count", 0)
        sync = _read_int(f"{pdir}/loss_of_dword_sync_count", 0)
        disparity = _read_int(f"{pdir}/running_disparity_error_count", 0)
        reset_prob = _read_int(f"{pdir}/phy_reset_problem_count", 0)
        sas_addr = _read_text(f"{pdir}/sas_address", "")
        proto = _read_text(f"{pdir}/target_port_protocols", "")

        p_attach = phy_to_port.get(pname, {})
        devs = p_attach.get("devs", [])
        uplinks = p_attach.get("expanders", [])

        idx_part = pname.split(":")[-1]
        phy_idx = int(idx_part) if idx_part.isdigit() else -1
        lane_group = f"PHYs {(phy_idx // 4) * 4}-{(phy_idx // 4) * 4 + 3}" if phy_idx >= 0 else ""

        entry = {
            "phy": pname,
            "parent": parent,
            "enabled": enabled,
            "linkrate": rate,
            "invalid_dword": dw,
            "sync_loss": sync,
            "disparity": disparity,
            "reset_problem": reset_prob,
            "sas_address": sas_addr,
            "protocol": proto,
            "lane_group": lane_group,
            "uplinks": uplinks,
            "devs": devs,
        }
        phys.append(entry)

        exp_bucket = expanders.setdefault(parent, {
            "name": parent,
            "phys_total": 0,
            "phys_active": 0,
            "drive_count": 0,
            "drives": [],
            "phys": [],
        })
        exp_bucket["phys_total"] += 1
        if devs or uplinks:
            exp_bucket["phys_active"] += 1
        exp_bucket["phys"].append(entry)

        for d in devs:
            dname = d["dev"]
            loc = {
                "expander": parent,
                "phy": pname,
                "port": p_attach.get("port", ""),
                "lane_group": lane_group,
                "linkrate": rate,
                "bay": d.get("bay") or d.get("enclosure_slot") or "",
                "invalid_dword": dw,
                "sync_loss": sync,
            }
            dev_location[dname] = loc
            exp_bucket["drives"].append({"dev": dname, **loc})

    for exp_bucket in expanders.values():
        # Deduplicate drives on wide ports
        seen = set()
        uniq = []
        for d in exp_bucket["drives"]:
            if d["dev"] not in seen:
                seen.add(d["dev"])
                uniq.append(d)
        exp_bucket["drives"] = uniq
        exp_bucket["drive_count"] = len(uniq)

    return {
        "available": True,
        "expanders": sorted(expanders.values(), key=lambda x: x["name"]),
        "phys": phys,
        "dev_location": dev_location,
    }


def sample_sas_phy_deltas(duration_sec: float = 5.0) -> list[dict[str, Any]]:
    """Live 5-second SAS PHY error catcher (equivalent to faultydrive_expander.sh)."""
    phy_dirs = sorted(glob.glob("/sys/class/sas_phy/phy-*"))
    if not phy_dirs:
        return []
    snap1: dict[str, tuple[int, int]] = {}
    for pdir in phy_dirs:
        name = os.path.basename(pdir)
        snap1[name] = (
            _read_int(f"{pdir}/invalid_dword_count", 0),
            _read_int(f"{pdir}/loss_of_dword_sync_count", 0),
        )
    time.sleep(max(1.0, min(duration_sec, 15.0)))
    topo = collect_sas_topology()
    phy_map = {p["phy"]: p for p in topo.get("phys", [])}

    results: list[dict[str, Any]] = []
    for pdir in phy_dirs:
        name = os.path.basename(pdir)
        dw2 = _read_int(f"{pdir}/invalid_dword_count", 0)
        sync2 = _read_int(f"{pdir}/loss_of_dword_sync_count", 0)
        dw1, sync1 = snap1.get(name, (dw2, sync2))
        ddw = dw2 - dw1
        dsync = sync2 - sync1
        if ddw > 0 or dsync > 0:
            meta = phy_map.get(name, {})
            results.append({
                "phy": name,
                "parent": meta.get("parent", ""),
                "linkrate": meta.get("linkrate", ""),
                "delta_dword": ddw,
                "delta_sync": dsync,
                "total_dword": dw2,
                "total_sync": sync2,
                "uplinks": meta.get("uplinks", []),
                "devs": meta.get("devs", []),
            })
    results.sort(key=lambda x: (x["delta_sync"], x["delta_dword"]), reverse=True)
    return results


def collect_block_devices(include_usb: bool = False) -> list[dict[str, Any]]:
    """Collect every physical block disk with partitions, sizes, mounts, I/O, and SAS location."""
    cols = "NAME,KNAME,PATH,TYPE,SIZE,MODEL,SERIAL,WWN,TRAN,ROTA,RM,FSTYPE,PTTYPE,LABEL,UUID,MOUNTPOINTS,LOG-SEC,PHY-SEC,HOTPLUG,STATE"
    rc, out = run_cmd(["lsblk", "-J", "-b", "-o", cols], timeout=12)
    if rc != 0:
        return []
    try:
        parsed = json.loads(out)
    except Exception:
        return []

    by_id_map = collect_by_id_map()
    io_rates = collect_disk_io_rates()
    topo = collect_sas_topology()
    dev_loc = topo.get("dev_location", {})

    disks: list[dict[str, Any]] = []
    for dev in parsed.get("blockdevices", []):
        if dev.get("type") != "disk":
            continue
        name = dev.get("name", "")
        if name.startswith(("loop", "ram", "zram", "sr", "fd")):
            continue

        children = dev.get("children") or []
        all_mounts: list[str] = []
        for mp in (dev.get("mountpoints") or []):
            if mp and mp not in all_mounts:
                all_mounts.append(mp)
        parts_clean = []
        for ch in children:
            ch_mps = [mp for mp in (ch.get("mountpoints") or []) if mp]
            for mp in ch_mps:
                if mp not in all_mounts:
                    all_mounts.append(mp)
            parts_clean.append({
                "name": ch.get("name", ""),
                "path": ch.get("path", ""),
                "size_bytes": int(ch.get("size") or 0),
                "fstype": ch.get("fstype") or "",
                "label": ch.get("label") or "",
                "uuid": ch.get("uuid") or "",
                "mountpoints": ch_mps,
            })

        links = by_id_map.get(name, [])
        pref_by_id = pick_preferred_by_id(links)
        serial = (dev.get("serial") or "").strip()
        model = (dev.get("model") or "Unknown Drive").strip()
        tran = (dev.get("tran") or "").lower().strip()
        if not tran and name.startswith("nvme"):
            tran = "nvme"
        size_bytes = int(dev.get("size") or 0)
        log_sec = int(dev.get("log-sec") or 512)
        phy_sec = int(dev.get("phy-sec") or log_sec)
        has_fs = bool(dev.get("fstype") or dev.get("pttype") or any(p["fstype"] for p in parts_clean))
        is_blank = (len(parts_clean) == 0) and (not has_fs) and (len(all_mounts) == 0)
        is_system = any(mp in ("/", "/boot", "/boot/efi", "/efi", "/home", "/var", "/usr", "/etc") for mp in all_mounts)

        # Disk usage for primary mount if mounted
        fs_used_bytes = None
        fs_total_bytes = None
        fs_used_pct = None
        primary_mnt = all_mounts[0] if all_mounts else ""
        if primary_mnt and os.path.isdir(primary_mnt):
            try:
                st = os.statvfs(primary_mnt)
                fs_total_bytes = st.f_blocks * st.f_frsize
                fs_avail = st.f_bavail * st.f_frsize
                fs_used_bytes = fs_total_bytes - (st.f_bfree * st.f_frsize)
                if fs_total_bytes > 0:
                    fs_used_pct = round((fs_used_bytes / fs_total_bytes) * 100.0, 2)
            except Exception:
                pass

        # Quick hwmon temp fallback (works without root for NVMe/drivetemp!)
        hwmon_temp = None
        for tfile in glob.glob(f"/sys/block/{name}/device/hwmon/hwmon*/temp1_input"):
            val = _read_int(tfile, 0)
            if 5000 <= val <= 110000:
                hwmon_temp = round(val / 1000.0)
                break
        if hwmon_temp is None and name.startswith("nvme"):
            ctrl = re.sub(r"n\d+$", "", name)
            for tfile in glob.glob(f"/sys/class/nvme/{ctrl}/hwmon*/temp1_input"):
                val = _read_int(tfile, 0)
                if 5000 <= val <= 110000:
                    hwmon_temp = round(val / 1000.0)
                    break

        disks.append({
            "dev": name,
            "path": dev.get("path") or f"/dev/{name}",
            "model": model,
            "serial": serial,
            "wwn": (dev.get("wwn") or "").strip(),
            "tran": tran or "unknown",
            "rota": bool(dev.get("rota")),
            "removable": bool(dev.get("rm")),
            "hotplug": bool(dev.get("hotplug")),
            "state": (dev.get("state") or "running").strip(),
            "size_bytes": size_bytes,
            "log_sec": log_sec,
            "phy_sec": phy_sec,
            "sector_unsupported": log_sec not in (512, 4096),
            "fstype": dev.get("fstype") or (parts_clean[0]["fstype"] if parts_clean else ""),
            "pttype": dev.get("pttype") or "",
            "label": dev.get("label") or (parts_clean[0]["label"] if parts_clean else ""),
            "by_id": pref_by_id,
            "by_id_all": links,
            "suggested_name": suggest_mount_name(pref_by_id, serial, name),
            "mountpoints": all_mounts,
            "primary_mount": primary_mnt,
            "partitions": parts_clean,
            "is_blank": is_blank,
            "is_system": is_system,
            "is_usb": tran == "usb",
            "fs_used_bytes": fs_used_bytes,
            "fs_total_bytes": fs_total_bytes,
            "fs_used_pct": fs_used_pct,
            "hwmon_temp": hwmon_temp,
            "io": io_rates.get(name, {"read_mbs": 0.0, "write_mbs": 0.0, "read_iops": 0.0, "write_iops": 0.0}),
            "sas": dev_loc.get(name),
        })

    return disks
