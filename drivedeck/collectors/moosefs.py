"""Optional MooseFS cluster, chunkserver, disk, and evacuation telemetry collector."""

from __future__ import annotations

import glob
import os
import re
import time
from pathlib import Path
from typing import Any

from .system import run_cmd

# Track overgoal / evacuation throughput over time for accurate ETA
_EVAC_HISTORY: list[tuple[float, int]] = []


def parse_local_mfs_configs(mfs_etc_dir: str = "/etc/mfs") -> dict[str, dict[str, Any]]:
    """Parse /etc/mfs/mfschunkserver-*.cfg & mfshdd-*.cfg into a dict keyed by drive ID."""
    etc = Path(mfs_etc_dir)
    configs: dict[str, dict[str, Any]] = {}
    if not etc.is_dir():
        return configs

    for cs_path in sorted(etc.glob("mfschunkserver-*.cfg")):
        drive_id = cs_path.name[len("mfschunkserver-") : -len(".cfg")]
        port = None
        master_host = ""
        hdd_file = etc / f"mfshdd-{drive_id}.cfg"
        leave_space = ""
        fsync = False
        try:
            for line in cs_path.read_text(errors="ignore").splitlines():
                s = line.strip()
                if not s or s.startswith("#") or "=" not in s:
                    continue
                k, v = [x.strip() for x in s.split("=", 1)]
                if k == "CSSERV_LISTEN_PORT" and v.isdigit():
                    port = int(v)
                elif k == "MASTER_HOST":
                    master_host = v
                elif k == "HDD_CONF_FILENAME":
                    hdd_file = Path(v)
                elif k == "HDD_LEAVE_SPACE_DEFAULT":
                    leave_space = v
                elif k == "HDD_FSYNC_BEFORE_CLOSE":
                    fsync = v == "1"
        except Exception:
            pass

        marked_removal = False
        mount_path = ""
        if hdd_file.is_file():
            try:
                for line in hdd_file.read_text(errors="ignore").splitlines():
                    s = line.strip()
                    if not s or s.startswith("#"):
                        continue
                    if s.startswith("*"):
                        marked_removal = True
                        mount_path = s.lstrip("*").strip().rstrip("/")
                    else:
                        mount_path = s.rstrip("/")
                    break
            except Exception:
                pass

        configs[drive_id] = {
            "id": drive_id,
            "port": port,
            "master_host": master_host,
            "cs_cfg": str(cs_path),
            "hdd_cfg": str(hdd_file),
            "mount_path": mount_path,
            "marked_removal": marked_removal,
            "leave_space": leave_space,
            "fsync": fsync,
            "retired": False,
        }

    return configs


def get_next_free_mfs_port(mfs_etc_dir: str = "/etc/mfs") -> int:
    """Compute the next unused MooseFS chunkserver port cleanly."""
    etc = Path(mfs_etc_dir)
    max_port = 9499
    used: set[int] = set()
    for pattern in ("mfschunkserver-*.cfg", "retired/mfschunkserver-*.cfg"):
        for p in etc.glob(pattern):
            try:
                for line in p.read_text(errors="ignore").splitlines():
                    if "CSSERV_LISTEN_PORT" in line and "=" in line:
                        v = line.split("=", 1)[1].strip()
                        if v.isdigit():
                            num = int(v)
                            used.add(num)
                            if num > max_port:
                                max_port = num
            except Exception:
                pass

    rc, ss_out = run_cmd(["ss", "-tlnH"], timeout=5)
    listening: set[int] = set()
    if rc == 0:
        for line in ss_out.splitlines():
            parts = line.split()
            if len(parts) >= 4 and ":" in parts[3]:
                pstr = parts[3].rsplit(":", 1)[-1]
                if pstr.isdigit():
                    listening.add(int(pstr))

    cand = max_port + 1
    while cand in used or cand in listening:
        cand += 1
    return cand


def collect_moosefs_status(cfg: dict[str, Any]) -> dict[str, Any]:
    """Collect MooseFS master summary, chunkservers, disks, missing files, and evacuation ETA."""
    master = cfg.get("master_host", "127.0.0.1")
    mfs_etc = cfg.get("mfs_etc_dir", "/etc/mfs")
    local_configs = parse_local_mfs_configs(mfs_etc)

    rc_sin, sin_out = run_cmd(["mfscli", "-H", master, "-n", "-SIN", "-p"], timeout=10)
    if rc_sin != 0 or "Can't connect" in sin_out:
        return {
            "available": True,
            "connected": False,
            "master_host": master,
            "error": sin_out.strip() or f"Cannot reach mfsmaster at {master}",
            "local_configs": local_configs,
            "next_free_port": get_next_free_mfs_port(mfs_etc),
        }

    summary: dict[str, Any] = {
        "master_version": "",
        "total_space_bytes": 0,
        "avail_space_bytes": 0,
        "free_space_bytes": 0,
        "trash_space_bytes": 0,
        "files": 0,
        "directories": 0,
        "chunks": 0,
        "redundancy_ratio": 0.0,
        "ram_used_bytes": 0,
        "last_save_status": "",
    }
    chunk_matrix: dict[str, int] = {
        "missing": 0,
        "endangered": 0,
        "undergoal": 0,
        "stable": 0,
        "overgoal": 0,
        "pending_deletion": 0,
        "to_be_removed": 0,
    }
    missing_files: list[dict[str, Any]] = []

    for line in sin_out.splitlines():
        cols = line.split("\t")
        if len(cols) < 2:
            continue
        if cols[0] == "master info:" and len(cols) >= 3:
            k, v = cols[1].strip().lower(), cols[2].strip()
            if k == "master version":
                summary["master_version"] = v
            elif k == "total space" and v.isdigit():
                summary["total_space_bytes"] = int(v)
            elif k == "avail space" and v.isdigit():
                summary["avail_space_bytes"] = int(v)
            elif k == "free space" and v.isdigit():
                summary["free_space_bytes"] = int(v)
            elif k == "trash space" and v.isdigit():
                summary["trash_space_bytes"] = int(v)
            elif k == "files" and v.isdigit():
                summary["files"] = int(v)
            elif k == "directories" and v.isdigit():
                summary["directories"] = int(v)
            elif k == "chunks" and v.isdigit():
                summary["chunks"] = int(v)
            elif k == "ram used" and v.isdigit():
                summary["ram_used_bytes"] = int(v)
            elif k == "last save status":
                summary["last_save_status"] = v
            elif k == "real data redundancy ratio":
                try:
                    summary["redundancy_ratio"] = float(v)
                except ValueError:
                    pass
        elif cols[0] == "all chunks matrix:" and len(cols) >= 3:
            k = cols[1].strip().lower().rstrip(":")
            v = cols[2].strip()
            if v.isdigit():
                if k == "chunkclass missing":
                    chunk_matrix["missing"] = int(v)
                elif k == "chunkclass endangered":
                    chunk_matrix["endangered"] = int(v)
                elif k == "chunkclass undergoal":
                    chunk_matrix["undergoal"] = int(v)
                elif k == "chunkclass stable":
                    chunk_matrix["stable"] = int(v)
                elif k == "chunkclass overgoal":
                    chunk_matrix["overgoal"] = int(v)
                elif k == "chunkclass pending deletion":
                    chunk_matrix["pending_deletion"] = int(v)
                elif k == "chunkclass to be removed":
                    chunk_matrix["to_be_removed"] = int(v)
        elif cols[0] == "missing files:" and len(cols) >= 6:
            missing_files.append({
                "path": cols[1].strip(),
                "inode": cols[2].strip(),
                "index": cols[3].strip(),
                "chunk_id": cols[4].strip(),
                "reason": cols[5].strip(),
            })

    # Chunkservers (-n -SCS -p)
    chunkservers: dict[int, dict[str, Any]] = {}
    disconnected: list[dict[str, Any]] = []
    rc_scs, scs_out = run_cmd(["mfscli", "-H", master, "-n", "-SCS", "-p"], timeout=10)
    if rc_scs == 0:
        for line in scs_out.splitlines():
            cols = line.split("\t")
            if not cols:
                continue
            if cols[0] == "chunkservers:" and len(cols) >= 16:
                try:
                    port = int(cols[2])
                except ValueError:
                    continue
                chunkservers[port] = {
                    "ip": cols[1],
                    "port": port,
                    "csid": cols[3],
                    "labels": cols[4],
                    "version": cols[5],
                    "queue": int(cols[6]) if cols[6].isdigit() else 0,
                    "queue_state": cols[7],
                    "maintenance": cols[8],
                    "reg_chunks": int(cols[9]) if cols[9].isdigit() else 0,
                    "reg_used_bytes": int(cols[10]) if cols[10].isdigit() else 0,
                    "reg_total_bytes": int(cols[11]) if cols[11].isdigit() else 0,
                    "rem_status": cols[12],
                    "rem_chunks": int(cols[13]) if cols[13].isdigit() else 0,
                    "rem_used_bytes": int(cols[14]) if cols[14].isdigit() else 0,
                    "rem_total_bytes": int(cols[15]) if cols[15].isdigit() else 0,
                }
            elif cols[0].startswith("Disconnected chunk servers:") and len(cols) >= 3:
                disconnected.append({"ip": cols[1], "port": cols[2]})

    # Disks (-SHD -p)
    disks_by_mount: dict[str, dict[str, Any]] = {}
    disks_by_port: dict[int, dict[str, Any]] = {}
    rc_shd, shd_out = run_cmd(["mfscli", "-H", master, "-n", "-SHD", "-p"], timeout=10)
    if rc_shd == 0:
        for line in shd_out.splitlines():
            cols = line.split("\t")
            if len(cols) >= 15 and cols[0] == "disks:":
                # Format: ip:port:/path/to/mnt/
                ip_path = cols[1].strip()
                m = re.match(r"^([^:]+):(\d+):(.+)$", ip_path)
                if not m:
                    continue
                ip, port_s, path_s = m.group(1), m.group(2), m.group(3).rstrip("/")
                port = int(port_s)
                read_bps = int(cols[5]) if cols[5].isdigit() else 0
                write_bps = int(cols[6]) if cols[6].isdigit() else 0
                used_b = int(cols[13]) if cols[13].isdigit() else 0
                total_b = int(cols[14]) if cols[14].isdigit() else 0
                d_info = {
                    "ip": ip,
                    "port": port,
                    "path": path_s,
                    "chunks": int(cols[2]) if cols[2].isdigit() else 0,
                    "last_error": cols[3].strip(),
                    "status": cols[4].strip(),
                    "read_mbs": round(read_bps / (1024 * 1024), 2),
                    "write_mbs": round(write_bps / (1024 * 1024), 2),
                    "read_ops": int(cols[10]) if cols[10].isdigit() else 0,
                    "write_ops": int(cols[11]) if cols[11].isdigit() else 0,
                    "used_bytes": used_b,
                    "total_bytes": total_b,
                    "used_pct": round((used_b / total_b) * 100.0, 2) if total_b > 0 else 0.0,
                }
                disks_by_mount[path_s] = d_info
                disks_by_port[port] = d_info

    # Active evacuations summary & live ETA
    evacuations: list[dict[str, Any]] = []
    now = time.monotonic()
    overgoal_now = chunk_matrix["overgoal"]
    total_evac_chunks = 0
    for port, cs in sorted(chunkservers.items()):
        if cs["rem_chunks"] > 0 or cs["rem_status"] in ("NOT READY", "READY"):
            disk_meta = disks_by_port.get(port, {})
            drive_id = os.path.basename(disk_meta.get("path", "")) if disk_meta.get("path") else f"port-{port}"
            total_evac_chunks += cs["rem_chunks"]
            evacuations.append({
                "drive_id": drive_id,
                "port": port,
                "mount_path": disk_meta.get("path", ""),
                "status": cs["rem_status"],
                "reg_chunks": cs["reg_chunks"],
                "rem_chunks": cs["rem_chunks"],
                "rem_used_bytes": cs["rem_used_bytes"],
                "read_mbs": disk_meta.get("read_mbs", 0.0),
                "last_error": disk_meta.get("last_error", "no errors"),
            })

    if evacuations and total_evac_chunks > 0:
        _EVAC_HISTORY.append((now, overgoal_now))
        # Keep last 30 min of samples
        while len(_EVAC_HISTORY) > 1 and (now - _EVAC_HISTORY[0][0]) > 1800:
            _EVAC_HISTORY.pop(0)
        pct = min(100.0, round((overgoal_now / total_evac_chunks) * 100.0, 2))
        chunks_per_sec = 0.0
        eta_hours = None
        if len(_EVAC_HISTORY) >= 2:
            dt = _EVAC_HISTORY[-1][0] - _EVAC_HISTORY[0][0]
            dc = _EVAC_HISTORY[-1][1] - _EVAC_HISTORY[0][1]
            if dt >= 10 and dc > 0:
                chunks_per_sec = dc / dt
                rem_c = max(total_evac_chunks - overgoal_now, 0)
                eta_hours = round((rem_c / chunks_per_sec) / 3600.0, 2)
        for ev in evacuations:
            if ev["status"] == "READY":
                ev["progress_pct"] = 100.0
                ev["eta_hours"] = 0.0
            else:
                ev["progress_pct"] = pct
                ev["overgoal_chunks"] = overgoal_now
                ev["chunks_per_sec"] = round(chunks_per_sec, 2)
                if eta_hours is not None:
                    ev["eta_hours"] = eta_hours
                elif ev["read_mbs"] > 1.0 and ev["rem_used_bytes"] > 0:
                    rem_mb = (ev["rem_used_bytes"] / (1024 * 1024)) * max(0.0, 1.0 - pct / 100.0)
                    ev["eta_hours"] = round((rem_mb / ev["read_mbs"]) / 3600.0, 2)
                else:
                    ev["eta_hours"] = None
    else:
        _EVAC_HISTORY.clear()

    return {
        "available": True,
        "connected": True,
        "master_host": master,
        "summary": summary,
        "chunk_matrix": chunk_matrix,
        "missing_files": missing_files,
        "chunkservers": chunkservers,
        "chunkserver_count": len(chunkservers),
        "disconnected": disconnected,
        "disks_by_mount": disks_by_mount,
        "disks_by_port": disks_by_port,
        "evacuations": evacuations,
        "local_configs": local_configs,
        "next_free_port": get_next_free_mfs_port(mfs_etc),
    }
