"""Unified live state aggregator combining System Drives, SMART/Helium, SAS, and MooseFS."""

from __future__ import annotations

import os
import socket
import time
from typing import Any

import psutil

from .collectors.firmware import collect_firmware_inventory
from .collectors.moosefs import collect_moosefs_status
from .collectors.smart import (
    evaluate_drive_health,
    get_cached_smart,
    load_health_monitor_smart,
    query_smart_live,
)
from .collectors.system import (
    collect_block_devices,
    collect_mounts,
    collect_sas_topology,
    run_cmd,
)
from .config import detect_moosefs_available, load_config


def collect_logs(mfs_enabled: bool, limit: int = 80) -> dict[str, list[str]]:
    """Collect recent health alerts, kernel disk/HBA messages, and MooseFS messages."""
    logs: dict[str, list[str]] = {"alerts": [], "kernel": [], "moosefs": []}

    rc, out = run_cmd(["journalctl", "-b", "-t", "mfs-health", "--no-pager", "-n", "40"], timeout=6)
    if rc == 0:
        logs["alerts"] = [l for l in out.splitlines() if l.strip() and not l.startswith("-- ")][-limit:]

    rc_k, out_k = run_cmd(["journalctl", "-b", "-k", "--no-pager", "-n", "400"], timeout=6)
    if rc_k == 0:
        filt = [
            l for l in out_k.splitlines()
            if any(tok in l.lower() for tok in ("mpt2sas", "mpt3sas", "sense key", "i/o error", "medium error", "btrfs: error", "xfs (", "ext4-fs error", "nvme", "scsi"))
            and "net_ratelimit" not in l.lower()
        ]
        logs["kernel"] = filt[-limit:]

    if mfs_enabled:
        rc_m, out_m = run_cmd(["journalctl", "-b", "--since", "12 hours ago", "--no-pager", "-n", "400"], timeout=6)
        if rc_m == 0:
            filt_m = [
                l for l in out_m.splitlines()
                if any(tok in l.lower() for tok in ("mfsmaster", "chunkserver", "mfs-health"))
                and not any(skip in l for skip in ("structure check loop", "Deactivated successfully", "Started ", "Finished ", "Starting ", "Consumed "))
            ]
            logs["moosefs"] = filt_m[-limit:]

    return logs


def collect_full_snapshot(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Assemble a complete live system + optional MooseFS snapshot for the dashboard."""
    cfg = cfg or load_config()
    mfs_enabled = detect_moosefs_available(cfg)

    disks = collect_block_devices(include_usb=bool(cfg.get("include_usb_discovery", False)))
    mounts = collect_mounts()
    sas_topo = collect_sas_topology()
    fw_inv = collect_firmware_inventory()
    drive_fw_map = fw_inv.get("drive_fw", {})
    mfs = collect_moosefs_status(cfg) if mfs_enabled else {"available": False, "connected": False}

    # Merge cached health-monitor SMART map (world-readable) + any live smartctl results
    hm_smart = load_health_monitor_smart(cfg.get("mfs_health_state", "/var/lib/mfs-health-monitor/state.json"))

    mfs_disks_by_mount = mfs.get("disks_by_mount", {}) if mfs.get("connected") else {}
    mfs_cs_by_port = mfs.get("chunkservers", {}) if mfs.get("connected") else {}
    mfs_local_cfgs = mfs.get("local_configs", {}) if mfs.get("available") else {}
    mfs_local_mounts = mfs.get("local_mounts", {}) if mfs.get("available") else {}

    # Build quick lookup from mount path -> local MFS config (handles BOTH dedicated and pooled chunkservers!)
    cfg_by_mount = dict(mfs_local_mounts)
    for c in mfs_local_cfgs.values():
        if c.get("mount_path") and c["mount_path"] not in cfg_by_mount:
            cfg_by_mount[c["mount_path"]] = {**c, "cs_id": c["id"]}
    mfs_mount_base = cfg.get("mfs_mount_base", "/mnt/mfsdrvs").rstrip("/")

    enriched_drives: list[dict[str, Any]] = []
    available_non_cluster: list[dict[str, Any]] = []

    counts = {
        "total": 0,
        "ok": 0,
        "warning": 0,
        "critical": 0,
        "unknown": 0,
        "moosefs": 0,
        "standalone": 0,
        "unassigned": 0,
        "helium_drives": 0,
        "helium_alerts": 0,
        "evacuating": 0,
    }
    max_temp = None
    total_read_mbs = 0.0
    total_write_mbs = 0.0

    for d in disks:
        dev_name = d["dev"]
        dev_path = d["path"]
        mps = d["mountpoints"]

        # Match MooseFS drive record by mountpoint, config mount_path, or by-id / serial
        matched_mfs_disk = None
        matched_local_cfg = None
        matched_mfs_id = None

        for mp in mps:
            mp_clean = mp.rstrip("/")
            if mp_clean in mfs_disks_by_mount:
                matched_mfs_disk = mfs_disks_by_mount[mp_clean]
                matched_mfs_id = os.path.basename(mp_clean)
            if mp_clean in cfg_by_mount:
                matched_local_cfg = cfg_by_mount[mp_clean]
                matched_mfs_id = os.path.basename(mp_clean) or matched_local_cfg.get("cs_id", matched_local_cfg["id"])

        # Fallback match via mount basename in local_mounts / local_configs against ALL by-id symlinks, WWN, or serial tokens
        if not matched_local_cfg and (cfg_by_mount or mfs_local_cfgs):
            by_ids = set(d.get("by_id_all") or [])
            if d.get("suggested_name"):
                by_ids.add(d["suggested_name"])
            serial_tokens = [tok for tok in (d.get("serial") or "").split() if len(tok) >= 6]
            wwn_clean = (d.get("wwn") or "").replace("0x", "").lower()
            for mp_key, cinfo in cfg_by_mount.items():
                cid = os.path.basename(mp_key) or cinfo.get("cs_id", cinfo["id"])
                cid_l = cid.lower()
                if (
                    cid in by_ids
                    or any(bid and (cid.startswith(bid) or bid in cid) for bid in by_ids)
                    or (wwn_clean and len(wwn_clean) >= 12 and wwn_clean in cid_l)
                    or any(tok in cid for tok in serial_tokens)
                ):
                    matched_local_cfg = cinfo
                    matched_mfs_id = cid
                    if mp_key in mfs_disks_by_mount:
                        matched_mfs_disk = mfs_disks_by_mount[mp_key]
                    break

        if not matched_mfs_disk and matched_local_cfg and not matched_local_cfg.get("is_pooled") and matched_local_cfg.get("port"):
            matched_mfs_disk = mfs.get("disks_by_port", {}).get(matched_local_cfg["port"])

        matched_cs = None
        if matched_mfs_disk and matched_mfs_disk.get("port") in mfs_cs_by_port:
            matched_cs = mfs_cs_by_port[matched_mfs_disk["port"]]
        elif matched_local_cfg and matched_local_cfg.get("port") in mfs_cs_by_port:
            matched_cs = mfs_cs_by_port[matched_local_cfg["port"]]

        is_mfs = bool(matched_mfs_disk or matched_local_cfg)

        # Match SMART telemetry: live cache -> root live poll -> health-monitor state.json -> hwmon temp
        smart_data, _ = get_cached_smart(dev_path)
        if smart_data is None:
            smart_data, _ = query_smart_live(dev_path)
        if smart_data is None and hm_smart:
            lookup_keys = []
            if matched_mfs_id:
                lookup_keys.append(matched_mfs_id)
            if d["suggested_name"]:
                lookup_keys.append(d["suggested_name"])
            if d["by_id"]:
                lookup_keys.append(d["by_id"])
            for k in lookup_keys:
                if k in hm_smart:
                    smart_data = dict(hm_smart[k])
                    break
            if smart_data is None and d.get("serial") and len(d["serial"]) >= 6:
                for hk, hv in hm_smart.items():
                    if d["serial"] in hk:
                        smart_data = dict(hv)
                        break

        if smart_data is None and d.get("hwmon_temp") is not None:
            smart_data = {"health": "UNKNOWN", "temp": d["hwmon_temp"]}
        elif smart_data is not None and smart_data.get("temp") is None and d.get("hwmon_temp") is not None:
            smart_data["temp"] = d["hwmon_temp"]

        health_status, health_reasons = evaluate_drive_health(smart_data, matched_mfs_disk, cfg)

        # Determine role category
        if is_mfs:
            role = "moosefs"
        elif d["is_system"]:
            role = "system"
        elif d["is_blank"]:
            role = "unformatted"
        elif d["mountpoints"]:
            role = "mounted_other"
        else:
            role = "unmounted_formatted"

        is_pooled_cs = bool(matched_local_cfg and matched_local_cfg.get("is_pooled"))
        disk_status_l = (matched_mfs_disk or {}).get("status", "").lower()
        is_evacuating = bool(
            (matched_local_cfg and matched_local_cfg.get("marked_removal"))
            or ("removal" in disk_status_l)
            or (not is_pooled_cs and matched_cs and (matched_cs.get("rem_chunks", 0) > 0 or matched_cs.get("rem_status") in ("NOT READY", "READY")))
        )

        # Prefer MooseFS capacity & I/O stats for MFS drives if statvfs isn't visible
        used_bytes = matched_mfs_disk["used_bytes"] if matched_mfs_disk else d["fs_used_bytes"]
        total_bytes = matched_mfs_disk["total_bytes"] if matched_mfs_disk else (d["fs_total_bytes"] or d["size_bytes"])
        used_pct = matched_mfs_disk["used_pct"] if matched_mfs_disk else d["fs_used_pct"]

        r_mbs = d["io"]["read_mbs"] or (matched_mfs_disk["read_mbs"] if matched_mfs_disk else 0.0)
        w_mbs = d["io"]["write_mbs"] or (matched_mfs_disk["write_mbs"] if matched_mfs_disk else 0.0)
        total_read_mbs += r_mbs
        total_write_mbs += w_mbs

        temp_val = smart_data.get("temp") if smart_data else d.get("hwmon_temp")
        if temp_val is not None:
            max_temp = temp_val if max_temp is None else max(max_temp, temp_val)

        helium_val = smart_data.get("helium") if smart_data else None
        if helium_val is not None:
            counts["helium_drives"] += 1
            if helium_val <= int(cfg.get("helium_warn", 95)):
                counts["helium_alerts"] += 1

        counts["total"] += 1
        counts[health_status] = counts.get(health_status, 0) + 1
        if is_mfs:
            counts["moosefs"] += 1
        elif d["is_system"] or d["mountpoints"]:
            counts["standalone"] += 1
        else:
            counts["unassigned"] += 1
        if is_evacuating:
            counts["evacuating"] += 1

        media_type = "nvme" if (d["tran"] == "nvme" or dev_name.startswith("nvme")) else ("ssd" if not d.get("rota", True) else "hdd")
        dfw = drive_fw_map.get(dev_name, {})
        cs_labels = (matched_cs or {}).get("labels") or (matched_local_cfg or {}).get("labels") or "-"
        if cs_labels == "-":
            cs_labels = ""
        record = {
            **d,
            "media_type": media_type,
            "firmware_rev": dfw.get("firmware_rev", ""),
            "sg_dev": dfw.get("sg_dev", ""),
            "role": role,
            "is_mfs": is_mfs,
            "is_evacuating": is_evacuating,
            "mfs_id": matched_mfs_id or d["suggested_name"],
            "mfs": {
                "id": matched_mfs_id,
                "cs_id": (matched_local_cfg or {}).get("cs_id") or (matched_local_cfg or {}).get("id") or matched_mfs_id,
                "port": (matched_mfs_disk or matched_local_cfg or {}).get("port"),
                "mount_path": (matched_mfs_disk or {}).get("path") or (matched_local_cfg or {}).get("mount_path", ""),
                "status": (matched_mfs_disk or {}).get("status", "configured (offline)" if matched_local_cfg else ""),
                "last_error": (matched_mfs_disk or {}).get("last_error", ""),
                "chunks": (matched_mfs_disk or {}).get("chunks", 0),
                "labels": cs_labels,
                "is_pooled": is_pooled_cs,
                "pool_disk_count": (matched_local_cfg or {}).get("disk_count", 1),
                "marked_removal": bool(matched_local_cfg and matched_local_cfg.get("marked_removal")),
                "rem_status": (
                    "READY" if ("ready" in disk_status_l and "not ready" not in disk_status_l)
                    else ("NOT READY" if "removal" in disk_status_l else (matched_cs or {}).get("rem_status", ""))
                ),
                "rem_chunks": (matched_mfs_disk or {}).get("chunks", 0) if is_pooled_cs else (matched_cs or {}).get("rem_chunks", 0),
                "reg_chunks": (matched_cs or {}).get("reg_chunks", 0),
                "queue_state": (matched_cs or {}).get("queue_state", ""),
                "leave_space": (matched_local_cfg or {}).get("leave_space", ""),
                "fsync": (matched_local_cfg or {}).get("fsync", False),
            } if is_mfs else None,
            "smart": smart_data,
            "temp": temp_val,
            "helium": helium_val,
            "health_status": health_status,
            "health_reasons": health_reasons,
            "used_bytes": used_bytes,
            "total_bytes": total_bytes,
            "used_pct": used_pct,
            "io_display": {"read_mbs": round(r_mbs, 2), "write_mbs": round(w_mbs, 2)},
        }
        enriched_drives.append(record)

        # Populate non-cluster / assignable drives list for the Drive Management tab
        if not is_mfs and not d["is_system"]:
            available_non_cluster.append(record)

    # Sort drives: critical -> warning -> evacuating -> ok -> unknown, then device name
    sev_rank = {"critical": 0, "warning": 1, "ok": 2, "unknown": 3}
    enriched_drives.sort(key=lambda r: (sev_rank.get(r["health_status"], 9), 0 if r["is_evacuating"] else 1, r["dev"]))

    # Host system metrics
    mem = psutil.virtual_memory()
    load1, load5, load15 = os.getloadavg()
    uptime_sec = int(time.time() - psutil.boot_time())

    return {
        "timestamp": int(time.time()),
        "hostname": socket.gethostname(),
        "is_root": os.geteuid() == 0,
        "mode_effective": "moosefs" if mfs_enabled else "standalone",
        "config": cfg,
        "host": {
            "cpu_pct": psutil.cpu_percent(interval=None),
            "load": [round(load1, 2), round(load5, 2), round(load15, 2)],
            "mem_used_bytes": mem.used,
            "mem_total_bytes": mem.total,
            "mem_pct": mem.percent,
            "uptime_sec": uptime_sec,
        },
        "counts": counts,
        "max_temp": max_temp,
        "total_io": {
            "read_mbs": round(total_read_mbs, 1),
            "write_mbs": round(total_write_mbs, 1),
        },
        "mounts_health": {
            "ghosts": mounts["ghosts"],
            "stacked": mounts["stacked"],
        },
        "moosefs": mfs,
        "drives": enriched_drives,
        "available_drives": available_non_cluster,
        "sas": {
            "available": sas_topo["available"],
            "expanders": sas_topo["expanders"],
            "phy_count": len(sas_topo.get("phys", [])),
        },
        "firmware": {
            "hbas": fw_inv["hbas"],
            "expanders": fw_inv["expanders"],
            "tools": fw_inv["tools"],
            "has_sas_hardware": fw_inv["has_sas_hardware"],
        },
    }
