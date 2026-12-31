"""Optional MooseFS cluster, chunkserver, pooled-disk, storage class, and evacuation collector."""

from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Any

from .system import run_cmd

# Track overgoal / evacuation throughput over time for accurate ETA
_EVAC_HISTORY: list[tuple[float, int]] = []


def _parse_single_cs_cfg(cs_path: Path, cs_id: str, etc: Path) -> dict[str, Any]:
    port = None
    master_host = ""
    hdd_file = etc / (f"mfshdd-{cs_id}.cfg" if cs_id != "default" else "mfshdd.cfg")
    leave_space = ""
    fsync = False
    labels = ""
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
            elif k == "LABELS":
                labels = v
    except Exception:
        pass

    mounts: list[dict[str, Any]] = []
    if hdd_file.is_file():
        try:
            for line in hdd_file.read_text(errors="ignore").splitlines():
                s = line.strip()
                if not s or s.startswith("#"):
                    continue
                # Strip inline comments if any
                if " #" in s:
                    s = s.split(" #", 1)[0].strip()
                marked = s.startswith("*")
                # Handle optional space tokens like ">..." or "<..." or mount path
                raw_path = s.lstrip("*<>").strip()
                # Extract mount path token starting with '/'
                m_path = re.search(r"(/[^\s]+)", raw_path)
                if not m_path:
                    continue
                mp = m_path.group(1).rstrip("/")
                mounts.append({"path": mp, "marked_removal": marked})
        except Exception:
            pass

    first_mp = mounts[0]["path"] if mounts else ""
    any_marked = any(m["marked_removal"] for m in mounts)
    return {
        "id": cs_id,
        "port": port,
        "master_host": master_host,
        "cs_cfg": str(cs_path),
        "hdd_cfg": str(hdd_file),
        "labels": labels,
        "mounts": mounts,
        "mount_path": first_mp,
        "disk_count": len(mounts),
        "is_pooled": len(mounts) > 1,
        "marked_removal": any_marked,
        "leave_space": leave_space,
        "fsync": fsync,
        "retired": False,
    }


def parse_local_mfs_configs(mfs_etc_dir: str = "/etc/mfs") -> dict[str, dict[str, Any]]:
    """Parse /etc/mfs/mfschunkserver-*.cfg (and active mfschunkserver.cfg) including pooled multi-drive configs."""
    etc = Path(mfs_etc_dir)
    configs: dict[str, dict[str, Any]] = {}
    if not etc.is_dir():
        return configs

    # Check standard default mfschunkserver.cfg if it has active mount lines in mfshdd.cfg
    default_cs = etc / "mfschunkserver.cfg"
    if default_cs.is_file():
        parsed_def = _parse_single_cs_cfg(default_cs, "default", etc)
        if parsed_def["mounts"]:
            if parsed_def["port"] is None:
                parsed_def["port"] = 9422
            configs["default"] = parsed_def

    for cs_path in sorted(etc.glob("mfschunkserver-*.cfg")):
        cs_id = cs_path.name[len("mfschunkserver-") : -len(".cfg")]
        configs[cs_id] = _parse_single_cs_cfg(cs_path, cs_id, etc)

    return configs


def build_local_mount_index(local_configs: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Map every mount_path -> its owning chunkserver config + per-mount removal state."""
    by_mount: dict[str, dict[str, Any]] = {}
    for cs_id, cinfo in local_configs.items():
        for m in cinfo.get("mounts") or []:
            mp = m["path"].rstrip("/")
            by_mount[mp] = {
                **cinfo,
                "cs_id": cs_id,
                "mount_path": mp,
                "marked_removal": bool(m["marked_removal"]),
            }
    return by_mount


def get_next_free_mfs_port(mfs_etc_dir: str = "/etc/mfs") -> int:
    """Compute the next unused MooseFS chunkserver port cleanly."""
    etc = Path(mfs_etc_dir)
    max_port = 9499
    used: set[int] = set()
    for pattern in ("mfschunkserver.cfg", "mfschunkserver-*.cfg", "retired/mfschunkserver-*.cfg"):
        for p in etc.glob(pattern):
            try:
                for line in p.read_text(errors="ignore").splitlines():
                    s = line.strip()
                    if not s or s.startswith("#"):
                        continue
                    if "CSSERV_LISTEN_PORT" in s and "=" in s:
                        v = s.split("=", 1)[1].strip()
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


def collect_storage_classes(master: str) -> list[dict[str, Any]]:
    """Parse MooseFS 4.x storage classes from `mfscli -H <master> -n -SSC -p`."""
    rc, out = run_cmd(["mfscli", "-H", master, "-n", "-SSC", "-p"], timeout=8)
    if rc != 0:
        return []

    classes: dict[int, dict[str, Any]] = {}
    for line in out.splitlines():
        cols = line.split("\t")
        if len(cols) < 4 or cols[0] != "storage classes:":
            continue
        row_type = cols[1].strip().upper()
        if not cols[2].strip().isdigit():
            continue
        sc_id = int(cols[2].strip())
        entry = classes.setdefault(sc_id, {
            "id": sc_id,
            "name": f"class-{sc_id}",
            "admin_only": False,
            "mode": "STD",
            "arch_delay": "-",
            "files": 0,
            "dirs": 0,
            "keep_desc": "",
            "keep_expr": "",
            "create_desc": "",
            "create_expr": "",
            "arch_desc": "",
            "arch_expr": "",
            "trash_desc": "",
            "trash_expr": "",
        })
        if row_type == "COMMON" and len(cols) >= 14:
            entry["name"] = cols[3].strip()
            entry["admin_only"] = cols[6].strip().upper() == "YES"
            entry["mode"] = cols[7].strip()
            entry["arch_delay"] = cols[9].strip()
            entry["files"] = int(cols[12]) if cols[12].strip().isdigit() else 0
            entry["dirs"] = int(cols[13]) if cols[13].strip().isdigit() else 0
        elif row_type == "KEEP" and len(cols) >= 13:
            entry["keep_desc"] = cols[11].strip()
            entry["keep_expr"] = cols[12].strip()
        elif row_type == "CREATE" and len(cols) >= 13:
            entry["create_desc"] = cols[11].strip()
            entry["create_expr"] = cols[12].strip()
        elif row_type == "ARCH" and len(cols) >= 13:
            entry["arch_desc"] = cols[11].strip()
            entry["arch_expr"] = cols[12].strip()
        elif row_type == "TRASH" and len(cols) >= 13:
            entry["trash_desc"] = cols[11].strip()
            entry["trash_expr"] = cols[12].strip()

    return sorted(classes.values(), key=lambda c: c["id"])


def collect_moosefs_status(cfg: dict[str, Any]) -> dict[str, Any]:
    """Collect MooseFS master summary, chunkservers, pooled disks, storage classes, and evacuation ETA."""
    master = cfg.get("master_host", "127.0.0.1")
    mfs_etc = cfg.get("mfs_etc_dir", "/etc/mfs")
    local_configs = parse_local_mfs_configs(mfs_etc)
    local_mounts = build_local_mount_index(local_configs)

    rc_sin, sin_out = run_cmd(["mfscli", "-H", master, "-n", "-SIN", "-p"], timeout=10)
    if rc_sin != 0 or "Can't connect" in sin_out:
        return {
            "available": True,
            "connected": False,
            "master_host": master,
            "error": sin_out.strip() or f"Cannot reach mfsmaster at {master}",
            "local_configs": local_configs,
            "local_mounts": local_mounts,
            "storage_classes": [],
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

    # Disks (-SHD -p) — supports multiple disks per port (pooled chunkservers!)
    disks_by_mount: dict[str, dict[str, Any]] = {}
    disks_by_port: dict[int, dict[str, Any]] = {}
    disks_by_port_list: dict[int, list[dict[str, Any]]] = {}
    rc_shd, shd_out = run_cmd(["mfscli", "-H", master, "-n", "-SHD", "-p"], timeout=10)
    if rc_shd == 0:
        for line in shd_out.splitlines():
            cols = line.split("\t")
            if len(cols) >= 15 and cols[0] == "disks:":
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
                disks_by_port.setdefault(port, d_info)
                disks_by_port_list.setdefault(port, []).append(d_info)

    # Enrich local_configs with live online/label info from master
    for cs_id, cinfo in local_configs.items():
        p = cinfo.get("port")
        live_cs = chunkservers.get(p) if p else None
        live_disks = disks_by_port_list.get(p, []) if p else []
        cinfo["online"] = live_cs is not None
        cinfo["live_labels"] = live_cs["labels"] if live_cs else (cinfo.get("labels") or "-")
        cinfo["live_disk_count"] = len(live_disks)
        if len(live_disks) > 1:
            cinfo["is_pooled"] = True

    # Storage classes (-SSC -p)
    storage_classes = collect_storage_classes(master)

    # Active evacuations summary & live ETA (works for both single-drive and pooled chunkservers!)
    evacuations: list[dict[str, Any]] = []
    now = time.monotonic()
    overgoal_now = chunk_matrix["overgoal"]
    total_evac_chunks = 0

    for port, cs in sorted(chunkservers.items()):
        if cs["rem_chunks"] > 0 or cs["rem_status"] in ("NOT READY", "READY"):
            p_disks = disks_by_port_list.get(port, [])
            evac_disks = [d for d in p_disks if "removal" in d["status"].lower() or "ready" in d["status"].lower()]
            if not evac_disks and p_disks:
                evac_disks = [p_disks[0]]
            if evac_disks:
                for dm in evac_disks:
                    mp = dm["path"]
                    lm = local_mounts.get(mp, {})
                    drive_id = os.path.basename(mp) if mp else f"port-{port}"
                    is_ready = "ready" in dm["status"].lower() and "not ready" not in dm["status"].lower()
                    rem_ch = dm["chunks"] if len(p_disks) > 1 else cs["rem_chunks"]
                    total_evac_chunks += rem_ch
                    evacuations.append({
                        "drive_id": drive_id,
                        "cs_id": lm.get("cs_id", drive_id),
                        "port": port,
                        "mount_path": mp,
                        "is_pooled": len(p_disks) > 1,
                        "status": "READY" if (is_ready or cs["rem_status"] == "READY") else "NOT READY",
                        "reg_chunks": cs["reg_chunks"],
                        "rem_chunks": rem_ch,
                        "rem_used_bytes": dm["used_bytes"] if len(p_disks) > 1 else cs["rem_used_bytes"],
                        "read_mbs": dm["read_mbs"],
                        "last_error": dm["last_error"],
                    })
            else:
                total_evac_chunks += cs["rem_chunks"]
                evacuations.append({
                    "drive_id": f"port-{port}",
                    "cs_id": f"port-{port}",
                    "port": port,
                    "mount_path": "",
                    "is_pooled": False,
                    "status": cs["rem_status"],
                    "reg_chunks": cs["reg_chunks"],
                    "rem_chunks": cs["rem_chunks"],
                    "rem_used_bytes": cs["rem_used_bytes"],
                    "read_mbs": 0.0,
                    "last_error": "no errors",
                })

    if evacuations and total_evac_chunks > 0:
        _EVAC_HISTORY.append((now, overgoal_now))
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
        "disks_by_port_list": disks_by_port_list,
        "storage_classes": storage_classes,
        "evacuations": evacuations,
        "local_configs": local_configs,
        "local_mounts": local_mounts,
        "next_free_port": get_next_free_mfs_port(mfs_etc),
    }
