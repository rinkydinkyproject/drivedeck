"""Portable configuration management for DriveDeck."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any

CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "drivedeck"
CONFIG_PATH = CONFIG_DIR / "config.json"

DEFAULT_CONFIG: dict[str, Any] = {
    "mode": "auto",  # "auto" | "moosefs" | "standalone"
    "listen_host": "127.0.0.1",  # Set "0.0.0.0" to view dashboard from other monitors/LAN devices
    "listen_port": 8787,
    "poll_interval_sec": 4,
    "master_host": "127.0.0.1",
    "mfs_etc_dir": "/etc/mfs",
    "mfs_mount_base": "/mnt/mfsdrvs",
    "mfs_data_base": "/var/lib/mfs",
    "mfs_client_mount": "/mnt/mfs",
    "mfs_user": "mfs",
    "mfs_group": "mfs",
    "mfs_health_state": "/var/lib/mfs-health-monitor/state.json",
    "temp_warn_c": 52,
    "temp_crit_c": 60,
    "helium_warn": 95,
    "helium_crit": 50,
    "default_leave_space": "50GiB",
    "default_nice_level": 5,
    "default_fsync": True,
    "include_usb_discovery": False,
}


def detect_master_host() -> str:
    """Best-effort auto-detection of MooseFS master host on any Linux system."""
    conf_candidates = [
        Path("/etc/mfs/health-monitor.conf"),
        Path("/etc/mfs/mfschunkserver.cfg"),
    ]
    for p in conf_candidates:
        if p.exists():
            try:
                for line in p.read_text(errors="ignore").splitlines():
                    s = line.strip()
                    if s.startswith("MASTER_HOST") and "=" in s:
                        val = s.split("=", 1)[1].strip().strip('"').strip("'")
                        if val:
                            return val
            except Exception:
                pass
    # Scan per-drive chunkserver configs if present
    mfs_etc = Path("/etc/mfs")
    if mfs_etc.is_dir():
        for p in sorted(mfs_etc.glob("mfschunkserver-*.cfg"))[:3]:
            try:
                for line in p.read_text(errors="ignore").splitlines():
                    s = line.strip()
                    if s.startswith("MASTER_HOST") and "=" in s:
                        val = s.split("=", 1)[1].strip().strip('"').strip("'")
                        if val:
                            return val
            except Exception:
                pass
    return "127.0.0.1"


def detect_mfs_client_mount() -> str:
    """Detect active MooseFS FUSE client mountpoint (e.g. /mnt/mfs) via /proc/mounts."""
    try:
        for line in Path("/proc/mounts").read_text(errors="ignore").splitlines():
            parts = line.split()
            if len(parts) >= 3 and (parts[2] == "fuse.mfs" or parts[0].startswith("mfs#")):
                return parts[1]
    except Exception:
        pass
    return "/mnt/mfs"


def load_config() -> dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    if not CONFIG_PATH.exists():
        cfg["master_host"] = detect_master_host()
        cfg["mfs_client_mount"] = detect_mfs_client_mount()
        return cfg
    try:
        user_cfg = json.loads(CONFIG_PATH.read_text())
        if isinstance(user_cfg, dict):
            cfg.update(user_cfg)
    except Exception:
        pass
    return cfg


def save_config(updates: dict[str, Any]) -> dict[str, Any]:
    cfg = load_config()
    for k, v in updates.items():
        if k in DEFAULT_CONFIG:
            cfg[k] = v
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2) + "\n")
    tmp.replace(CONFIG_PATH)
    return cfg


def detect_moosefs_available(cfg: dict[str, Any]) -> bool:
    """Return True if MooseFS binaries or configs exist and mode is not forced standalone."""
    if cfg.get("mode") == "standalone":
        return False
    has_cli = shutil.which("mfscli") is not None
    has_etc = Path(cfg.get("mfs_etc_dir", "/etc/mfs")).is_dir()
    if cfg.get("mode") == "moosefs":
        return has_cli or has_etc
    return has_cli and has_etc
