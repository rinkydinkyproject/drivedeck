#!/usr/bin/env python3
"""
DriveDeck Privileged Action Helper (drivedeck-helper)

Executed directly when DriveDeck runs as root, or via `pkexec` when DriveDeck
runs as an unprivileged desktop user. Every mutating action supports `--dry-run`,
enforces strict system-disk safety checks, and outputs structured JSON on stdout.
"""

from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

PROTECTED_MOUNTS = {"/", "/boot", "/boot/efi", "/efi", "/home", "/var", "/usr", "/etc"}
ALLOWED_FS = {"xfs", "ext4", "btrfs"}
EXTRA_BIN_DIRS = [
    "/usr/local/sbin",
    "/usr/local/bin",
    "/usr/sbin",
    "/usr/bin",
    "/sbin",
    "/bin",
    "/opt/MegaRAID/storcli",
    "/opt/MegaRAID/perccli",
]


def find_tool(*names: str) -> str | None:
    search_path = os.pathsep.join([os.environ.get("PATH", ""), *EXTRA_BIN_DIRS])
    for n in names:
        p = shutil.which(n, path=search_path)
        if p:
            return p
    return None


def log_line(msg: str = "") -> None:
    print(msg, flush=True)


def run_stream(cmd: list[str], timeout: int | None = None) -> int:
    """Execute a command and stream combined stdout/stderr live line-by-line."""
    log_line(f"$ {' '.join(shlex.quote(c) for c in cmd)}")
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            errors="replace",
        )
        assert proc.stdout is not None
        start = time.monotonic()
        for line in proc.stdout:
            sys.stdout.write(line)
            sys.stdout.flush()
            if timeout and (time.monotonic() - start) > timeout:
                proc.kill()
                log_line(f"\n[TIMEOUT] Command exceeded {timeout}s and was terminated.")
                return 124
        return proc.wait()
    except FileNotFoundError:
        log_line(f"[ERROR] Command not found: {cmd[0]}")
        return 127
    except Exception as exc:
        log_line(f"[ERROR] Execution failed: {exc}")
        return 1


def check_active_mfs_evacuations(mfs_etc_dir: str = "/etc/mfs") -> list[str]:
    """Return list of MooseFS drive IDs currently marked '*' for evacuation."""
    evacs: list[str] = []
    etc = Path(mfs_etc_dir)
    if not etc.is_dir():
        return evacs
    for p in sorted(etc.glob("mfshdd-*.cfg")):
        try:
            txt = p.read_text(errors="ignore")
            if re.search(r"^\s*\*/", txt, re.M):
                evacs.append(p.name.removeprefix("mfshdd-").removesuffix(".cfg"))
        except Exception:
            pass
    return evacs


def verify_firmware_file(path_str: str) -> tuple[Path, int, str]:
    """Validate firmware image exists, is a regular file <= 64 MiB, and return (Path, size, sha256)."""
    if not path_str:
        log_line("[ERROR] Firmware file path is required.")
        sys.exit(1)
    p = Path(path_str).expanduser().resolve()
    if not p.exists() or not p.is_file():
        log_line(f"[ERROR] Firmware file does not exist or is not a regular file: {p}")
        sys.exit(1)
    size = p.stat().st_size
    if size <= 0 or size > 64 * 1024 * 1024:
        log_line(f"[ERROR] Firmware file size out of safe range (1B .. 64MiB): {size} bytes")
        sys.exit(1)
    h = hashlib.sha256()
    with p.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return p, size, h.hexdigest()


def validate_sg_enclosure(sg_path: str) -> str:
    """Ensure target is a real SCSI Generic SES enclosure device (type == 13)."""
    if not sg_path or not re.match(r"^/dev/sg[0-9]+$", sg_path):
        log_line(f"[ERROR] Invalid SCSI generic enclosure path (expected /dev/sgN): {sg_path}")
        sys.exit(1)
    sg_name = os.path.basename(sg_path)
    type_file = Path(f"/sys/class/scsi_generic/{sg_name}/device/type")
    if not type_file.is_file():
        log_line(f"[ERROR] Device {sg_path} does not exist in sysfs.")
        sys.exit(1)
    dev_type = type_file.read_text(errors="ignore").strip()
    if dev_type != "13":
        log_line(f"[ERROR] REFUSED: {sg_path} is SCSI device type {dev_type}, NOT an Enclosure Services device (type 13)!")
        sys.exit(1)
    return sg_path


def run(cmd: list[str], timeout: int = 120) -> tuple[int, str]:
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


def emit(ok: bool, message: str, **extra: Any) -> None:
    payload = {"ok": ok, "message": message, **extra}
    print(json.dumps(payload, indent=2))
    sys.exit(0 if ok else 1)


def validate_dev(dev: str) -> str:
    """Resolve and validate a block device path."""
    if not dev or not re.match(r"^/dev/[A-Za-z0-9/_.:-]+$", dev):
        emit(False, f"Invalid device path: {dev}")
    real = os.path.realpath(dev)
    if not real.startswith("/dev/") or not os.path.exists(real):
        emit(False, f"Block device does not exist: {dev}")
    return real


def validate_safe_id(name: str) -> str:
    if not name or not re.match(r"^[A-Za-z0-9_.:-]+$", name):
        emit(False, f"Invalid drive ID: {name}")
    return name


def is_protected_disk(dev_real: str) -> str | None:
    """Return protected mountpoint if device or any child partition holds OS files."""
    rc, out = run(["lsblk", "-no", "MOUNTPOINTS", dev_real], timeout=10)
    if rc == 0:
        for line in out.splitlines():
            mp = line.strip()
            if mp in PROTECTED_MOUNTS or mp == "[SWAP]":
                return mp
    return None


def backup_fstab(logs: list[str]) -> str:
    ts = time.strftime("%Y-%m-%d_%H%M%S")
    bak = f"/etc/fstab.bak.{ts}"
    shutil.copy2("/etc/fstab", bak)
    logs.append(f"Backed up /etc/fstab -> {bak}")
    return bak


def comment_fstab_mount(mnt: str, reason: str, logs: list[str]) -> bool:
    fstab = Path("/etc/fstab")
    if not fstab.is_file():
        return False
    lines = fstab.read_text(errors="ignore").splitlines(keepends=True)
    changed = False
    out = []
    for line in lines:
        s = line.lstrip()
        if s and not s.startswith("#"):
            parts = s.split()
            if len(parts) >= 2 and parts[1].rstrip("/") == mnt.rstrip("/"):
                out.append(f"# {line.rstrip()}  # retired by DriveDeck: {reason}\n")
                changed = True
                continue
        out.append(line)
    if changed:
        backup_fstab(logs)
        fstab.write_text("".join(out))
        run(["systemctl", "daemon-reload"], timeout=15)
        logs.append(f"Commented out {mnt} in /etc/fstab and reloaded systemd")
    return changed


def get_next_free_port(etc_dir: str = "/etc/mfs") -> int:
    max_port = 9499
    used: set[int] = set()
    etc = Path(etc_dir)
    for pat in ("mfschunkserver-*.cfg", "retired/mfschunkserver-*.cfg"):
        for p in etc.glob(pat):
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
    rc, ss_out = run(["ss", "-tlnH"], timeout=5)
    listening: set[int] = set()
    if rc == 0:
        for line in ss_out.splitlines():
            parts = line.split()
            if len(parts) >= 4 and ":" in parts[3]:
                ps = parts[3].rsplit(":", 1)[-1]
                if ps.isdigit():
                    listening.add(int(ps))
    cand = max_port + 1
    while cand in used or cand in listening:
        cand += 1
    return cand


def pick_by_id(dev_real: str) -> str:
    base = os.path.basename(dev_real)
    links: list[str] = []
    d = Path("/dev/disk/by-id")
    if d.is_dir():
        for entry in sorted(d.iterdir()):
            if "-part" in entry.name:
                continue
            try:
                if os.path.basename(os.path.realpath(entry)) == base:
                    links.append(entry.name)
            except Exception:
                pass
    for pref in ("ata-", "nvme-", "scsi-3", "scsi-", "wwn-"):
        for link in links:
            if link.startswith(pref) and not link.startswith("nvme-eui."):
                return link
    return links[0] if links else ""


def check_smart_preflight(dev_real: str) -> dict[str, Any]:
    rc, out = run(["smartctl", "-H", "-A", "-i", dev_real], timeout=25)
    health = "UNKNOWN"
    m = re.search(r"overall-health self-assessment test result:\s*(.+)", out, re.I)
    if m:
        health = m.group(1).strip().upper()
    else:
        m2 = re.search(r"SMART Health Status:\s*(.+)", out, re.I)
        if m2:
            health = m2.group(1).strip().upper()
    helium = None
    bad_sectors = 0
    for line in out.splitlines():
        parts = line.strip().split()
        if len(parts) >= 10 and parts[0].isdigit():
            aid = int(parts[0])
            raw_m = re.match(r"^(\d+)", parts[9])
            raw_v = int(raw_m.group(1)) if raw_m else 0
            if aid in (5, 197, 198):
                bad_sectors += raw_v
            elif aid == 22 and "helium" in parts[1].lower() and parts[3].isdigit():
                helium = int(parts[3])
        mh = re.search(r"(?:Current\s+)?Helium\s+Level:\s*(\d+)", line, re.I)
        if mh and helium is None:
            helium = int(mh.group(1))
    return {
        "rc": rc,
        "health": health,
        "helium": helium,
        "bad_sectors": bad_sectors,
        "raw": out,
    }


def cmd_smart_scan(args: argparse.Namespace) -> None:
    if args.device == "all":
        rc, out = run(["lsblk", "-dn", "-o", "NAME,TYPE"], timeout=10)
        results = {}
        if rc == 0:
            for line in out.splitlines():
                parts = line.split()
                if len(parts) == 2 and parts[1] == "disk" and not parts[0].startswith(("loop", "ram", "zram", "sr")):
                    dp = f"/dev/{parts[0]}"
                    r_sc, s_out = run(["smartctl", "-H", "-A", "-i", dp], timeout=20)
                    results[dp] = {"rc": r_sc, "raw": s_out}
        emit(True, f"Scanned SMART on {len(results)} drives", results=results)
    else:
        dev_real = validate_dev(args.device)
        rc, out = run(["smartctl", "-a", dev_real], timeout=25)
        emit(True, f"SMART report captured for {dev_real}", device=dev_real, rc=rc, raw=out)


def cmd_smart_selftest(args: argparse.Namespace) -> None:
    dev_real = validate_dev(args.device)
    if args.test_type not in ("short", "long", "conveyance"):
        emit(False, f"Unsupported SMART test type: {args.test_type}")
    rc, out = run(["smartctl", "-t", args.test_type, dev_real], timeout=20)
    emit(rc == 0, f"SMART {args.test_type} self-test on {dev_real}", device=dev_real, output=out)


def cmd_add_drive(args: argparse.Namespace) -> None:
    dev_real = validate_dev(args.device)
    protected = is_protected_disk(dev_real)
    if protected:
        emit(False, f"REFUSED: {dev_real} is a protected OS/system disk ({protected})!")

    target_mode = args.target  # "moosefs" | "standalone"
    action = args.action       # "format" | "adopt"
    fstype = (args.fstype or "xfs").lower()
    if action == "format" and fstype not in ALLOWED_FS:
        emit(False, f"Unsupported filesystem '{fstype}' (allowed: xfs, ext4, btrfs)")

    # Sector size check
    rc_ls, sec_out = run(["lsblk", "-dn", "-o", "LOG-SEC,SERIAL,MODEL,SIZE", dev_real], timeout=8)
    log_sec = "512"
    serial = ""
    if rc_ls == 0 and sec_out.strip():
        toks = sec_out.strip().split()
        if toks:
            log_sec = toks[0]
        if len(toks) >= 2:
            serial = re.sub(r"[^A-Za-z0-9_-]", "", toks[1])
    if log_sec not in ("512", "4096"):
        emit(
            False,
            f"Unsupported logical sector size {log_sec}B on {dev_real}. "
            f"If this is a 520B NetApp/EMC SAS drive, reformat first with: sudo sg_format --format --size=512 {dev_real}",
        )

    by_id = pick_by_id(dev_real)
    drive_id = args.drive_id or (
        by_id if (by_id and (by_id.startswith("ata-") or not serial or serial in by_id))
        else (f"{by_id}_{serial}" if by_id and serial else os.path.basename(dev_real))
    )
    validate_safe_id(drive_id)

    mfs_etc = args.mfs_etc_dir or "/etc/mfs"
    mfs_mnt_base = (args.mfs_mount_base or "/mnt/mfsdrvs").rstrip("/")
    mfs_data_base = (args.mfs_data_base or "/var/lib/mfs").rstrip("/")
    mount_path = (args.mount_path or (f"{mfs_mnt_base}/{drive_id}" if target_mode == "moosefs" else f"/mnt/{drive_id}")).rstrip("/")

    if not mount_path.startswith("/") or mount_path in PROTECTED_MOUNTS:
        emit(False, f"Invalid or protected mount path: {mount_path}")

    port = int(args.port) if args.port else (get_next_free_port(mfs_etc) if target_mode == "moosefs" else 0)
    label = (args.label or f"DRV_{(serial or str(port) or os.path.basename(dev_real))[-8:]}")[:12]
    label = re.sub(r"[^A-Za-z0-9_-]", "_", label)

    plan: list[str] = []
    if action == "format":
        plan.append(f"Pre-flight SMART & Helium check on {dev_real}")
        plan.append(f"parted -s {dev_real} mklabel gpt && mkpart primary {fstype} 0% 100%")
        mkfs_preview = {
            "xfs": f"mkfs.xfs -f -L {label} <partition>",
            "ext4": f"mkfs.ext4 -F -L {label} <partition>",
            "btrfs": f"mkfs.btrfs -f -L {label} <partition>",
        }[fstype]
        plan.append(mkfs_preview)
        plan.append(f"mkdir -p {mount_path} && mount -o rw,noatime <partition> {mount_path}")
        if args.add_fstab:
            opts = "rw,noatime,noauto,nofail,x-gvfs-hide" if target_mode == "moosefs" else "rw,noatime,nofail"
            plan.append(f"Backup /etc/fstab and append: /dev/disk/by-id/{by_id}-part1 {mount_path} {fstype} {opts} 0 0")
    else:
        plan.append(f"Pre-flight SMART & Helium check on {dev_real}")
        plan.append(f"Verify/mount existing filesystem on {dev_real} -> {mount_path} (no formatting, data preserved)")

    if target_mode == "moosefs":
        cs_cfg = f"{mfs_etc}/mfschunkserver-{drive_id}.cfg"
        hdd_cfg = f"{mfs_etc}/mfshdd-{drive_id}.cfg"
        data_dir = f"{mfs_data_base}/chunkserver-{drive_id}"
        plan.append(f"chown {args.mfs_user}:{args.mfs_group} {mount_path} && mkdir -p {data_dir}")
        plan.append(f"Write {hdd_cfg} -> {mount_path}")
        plan.append(
            f"Write {cs_cfg} (MASTER_HOST={args.master_host}, PORT={port}, "
            f"LEAVE_SPACE={args.leave_space}, NICE={args.nice_level}, FSYNC={'1' if args.fsync else '0'})"
        )
        plan.append(f"mfschunkserver -c {cs_cfg} start")

    preflight = check_smart_preflight(dev_real) if os.geteuid() == 0 else None

    if args.dry_run:
        emit(
            True,
            f"Dry-run plan ready for {dev_real} ({target_mode}/{action})",
            dry_run=True,
            device=dev_real,
            drive_id=drive_id,
            mount_path=mount_path,
            port=port,
            label=label,
            plan=plan,
            preflight=preflight,
        )

    if os.geteuid() != 0:
        emit(False, "Root privileges are required to execute add-drive.")

    logs: list[str] = []
    if preflight:
        logs.append(
            f"SMART preflight: health={preflight['health']}, bad_sectors={preflight['bad_sectors']}, helium={preflight['helium']}"
        )
        if preflight["health"] not in ("PASSED", "OK", "UNKNOWN") and not args.force:
            emit(False, f"REFUSED: SMART health is {preflight['health']} on {dev_real}. Use Force to override.", logs=logs, preflight=preflight)
        if preflight["helium"] is not None and preflight["helium"] <= 50 and not args.force:
            emit(False, f"REFUSED: Helium_Level is CRITICAL ({preflight['helium']}%) on {dev_real}!", logs=logs, preflight=preflight)
        if preflight["bad_sectors"] > 0 and not args.force:
            emit(False, f"REFUSED: {dev_real} has {preflight['bad_sectors']} bad/pending sectors. Use Force to override.", logs=logs, preflight=preflight)

    dev_spec = f"/dev/disk/by-id/{by_id}" if by_id and os.path.exists(f"/dev/disk/by-id/{by_id}") else dev_real
    mount_target_dev = dev_spec

    if action == "format":
        # Double-check nothing is currently mounted on this disk
        rc_m, m_out = run(["lsblk", "-no", "MOUNTPOINTS", dev_real], timeout=8)
        if rc_m == 0 and m_out.strip():
            emit(False, f"REFUSED: {dev_real} currently has active mounts ({m_out.strip()}). Unmount first!", logs=logs)
        if not args.force:
            rc_b, b_out = run(["blkid", dev_real], timeout=8)
            if rc_b == 0 and b_out.strip():
                emit(False, f"REFUSED: {dev_real} already contains a filesystem/partition signature ({b_out.strip()}). Choose 'Adopt' or pass --force.", logs=logs)

        for cmd in (
            ["parted", "-s", dev_real, "mklabel", "gpt"],
            ["parted", "-s", "-a", "optimal", dev_real, "mkpart", "primary", fstype, "0%", "100%"],
        ):
            rc, out = run(cmd, timeout=60)
            logs.append(f"$ {' '.join(cmd)} -> rc={rc}\n{out.strip()}")
            if rc != 0:
                emit(False, f"Partitioning failed on {dev_real}", logs=logs)

        run(["partprobe", dev_real], timeout=15)
        run(["udevadm", "settle", "--timeout=15"], timeout=20)

        part_byid = f"{dev_spec}-part1"
        if not os.path.exists(part_byid):
            time.sleep(2)
            run(["udevadm", "settle", "--timeout=10"], timeout=15)
        if os.path.exists(part_byid):
            mount_target_dev = part_byid
        else:
            # Fallback to kernel partition name (nvme0n1p1 vs sdx1)
            p_suffix = "p1" if os.path.basename(dev_real)[-1].isdigit() else "1"
            mount_target_dev = f"{dev_real}{p_suffix}"

        mkfs_cmd = {
            "xfs": ["mkfs.xfs", "-f", "-L", label, mount_target_dev],
            "ext4": ["mkfs.ext4", "-F", "-L", label, mount_target_dev],
            "btrfs": ["mkfs.btrfs", "-f", "-L", label, mount_target_dev],
        }[fstype]
        rc, out = run(mkfs_cmd, timeout=180)
        logs.append(f"$ {' '.join(mkfs_cmd)} -> rc={rc}\n{out.strip()}")
        if rc != 0:
            emit(False, f"Filesystem format ({fstype}) failed on {mount_target_dev}", logs=logs)

        os.makedirs(mount_path, exist_ok=True)
        rc, out = run(["mount", "-o", "rw,noatime", mount_target_dev, mount_path], timeout=30)
        logs.append(f"$ mount -o rw,noatime {mount_target_dev} {mount_path} -> rc={rc} {out.strip()}")
        if rc != 0:
            emit(False, f"Mount failed on {mount_path}", logs=logs)

        if args.add_fstab:
            fstab_text = Path("/etc/fstab").read_text(errors="ignore")
            if f" {mount_path} " not in fstab_text:
                backup_fstab(logs)
                opts = "rw,noatime,noauto,nofail,x-gvfs-hide" if target_mode == "moosefs" else "rw,noatime,nofail"
                with open("/etc/fstab", "a") as fh:
                    fh.write(f"{mount_target_dev} {mount_path} {fstype} {opts} 0 0\n")
                run(["systemctl", "daemon-reload"], timeout=15)
                logs.append(f"Added {mount_path} to /etc/fstab")
    else:
        # Adopt existing drive/partition without formatting
        rc_fm, fm_out = run(["findmnt", "-rn", "-o", "SOURCE,OPTIONS", "--mountpoint", mount_path], timeout=8)
        if rc_fm != 0 or not fm_out.strip():
            # Try mounting first partition or raw disk
            p_suffix = "p1" if os.path.basename(dev_real)[-1].isdigit() else "1"
            cand = f"{dev_spec}-part1" if os.path.exists(f"{dev_spec}-part1") else (f"{dev_real}{p_suffix}" if os.path.exists(f"{dev_real}{p_suffix}") else dev_spec)
            os.makedirs(mount_path, exist_ok=True)
            rc, out = run(["mount", "-o", "rw,noatime", cand, mount_path], timeout=30)
            logs.append(f"$ mount -o rw,noatime {cand} {mount_path} -> rc={rc} {out.strip()}")
            if rc != 0:
                emit(False, f"Could not mount existing filesystem {cand} -> {mount_path}", logs=logs)
        else:
            logs.append(f"Confirmed already mounted rw at {mount_path}: {fm_out.strip()}")

    if target_mode == "moosefs":
        cs_cfg = Path(mfs_etc) / f"mfschunkserver-{drive_id}.cfg"
        hdd_cfg = Path(mfs_etc) / f"mfshdd-{drive_id}.cfg"
        data_dir = Path(mfs_data_base) / f"chunkserver-{drive_id}"

        if cs_cfg.exists() and not args.force:
            emit(False, f"Chunkserver config already exists: {cs_cfg}", logs=logs)

        run(["chown", f"{args.mfs_user}:{args.mfs_group}", mount_path], timeout=15)
        data_dir.mkdir(parents=True, exist_ok=True)
        run(["chown", "-R", f"{args.mfs_user}:{args.mfs_group}", str(data_dir)], timeout=15)

        hdd_cfg.write_text(f"{mount_path}\n")
        cs_cfg.write_text(
            f"MASTER_HOST = {args.master_host}\n"
            f"SYSLOG_IDENT = chunkserver-{drive_id}\n"
            f"CSSERV_LISTEN_PORT = {port}\n"
            f"DATA_PATH = {data_dir}\n"
            f"HDD_CONF_FILENAME = {hdd_cfg}\n"
            f"HDD_LEAVE_SPACE_DEFAULT = {args.leave_space}\n"
            f"NICE_LEVEL = {args.nice_level}\n"
            f"HDD_FSYNC_BEFORE_CLOSE = {'1' if args.fsync else '0'}\n"
        )
        logs.append(f"Wrote {hdd_cfg} and {cs_cfg} (port {port})")

        rc, out = run(["mfschunkserver", "-c", str(cs_cfg), "start"], timeout=30)
        logs.append(f"$ mfschunkserver -c {cs_cfg} start -> rc={rc}\n{out.strip()}")
        if rc != 0:
            emit(False, f"Failed to start chunkserver {cs_cfg}", logs=logs)

    emit(
        True,
        f"Successfully added {drive_id} at {mount_path}" + (f" (MooseFS port {port})" if target_mode == "moosefs" else " (Standalone)"),
        drive_id=drive_id,
        mount_path=mount_path,
        port=port,
        logs=logs,
    )


def cmd_evacuate_drive(args: argparse.Namespace) -> None:
    drive_id = validate_safe_id(args.drive_id)
    etc = Path(args.mfs_etc_dir or "/etc/mfs")
    hdd_cfg = etc / f"mfshdd-{drive_id}.cfg"
    cs_cfg = etc / f"mfschunkserver-{drive_id}.cfg"
    if not hdd_cfg.is_file() or not cs_cfg.is_file():
        emit(False, f"Missing MooseFS configs for {drive_id} in {etc}")

    text = hdd_cfg.read_text(errors="ignore")
    already_marked = bool(re.search(r"^\s*\*/", text, re.M))
    plan = [
        f"Mark '*' in {hdd_cfg}" if not already_marked else f"{hdd_cfg} already marked with '*'",
        f"Reload running chunkserver {cs_cfg} (or start if stopped)",
    ]
    if args.dry_run:
        emit(True, f"Dry-run evacuation plan for {drive_id}", dry_run=True, plan=plan)

    if os.geteuid() != 0:
        emit(False, "Root privileges required to start evacuation.")

    logs: list[str] = []
    if not already_marked:
        new_text = re.sub(r"^(\s*)(/[^\s]+)", r"\1*\2", text, flags=re.M)
        hdd_cfg.write_text(new_text)
        logs.append(f"Marked {hdd_cfg} with '*': {new_text.strip()}")
    else:
        logs.append(f"{hdd_cfg} already marked with '*'")

    rc_pg, _ = run(["pgrep", "-f", str(cs_cfg)], timeout=5)
    action = "reload" if rc_pg == 0 else "start"
    rc, out = run(["mfschunkserver", "-c", str(cs_cfg), action], timeout=30)
    logs.append(f"$ mfschunkserver -c {cs_cfg} {action} -> rc={rc}\n{out.strip()}")
    emit(rc == 0, f"Evacuation started for {drive_id} (chunkserver {action})", drive_id=drive_id, logs=logs)


def cmd_retire_drive(args: argparse.Namespace) -> None:
    drive_id = validate_safe_id(args.drive_id)
    etc = Path(args.mfs_etc_dir or "/etc/mfs")
    retired_dir = etc / "retired"
    cs_cfg = etc / f"mfschunkserver-{drive_id}.cfg"
    hdd_cfg = etc / f"mfshdd-{drive_id}.cfg"
    mnt = f"{(args.mfs_mount_base or '/mnt/mfsdrvs').rstrip('/')}/{drive_id}"

    # Verify MooseFS READY status unless --force
    port = None
    if cs_cfg.is_file():
        for line in cs_cfg.read_text(errors="ignore").splitlines():
            if "CSSERV_LISTEN_PORT" in line and "=" in line:
                v = line.split("=", 1)[1].strip()
                if v.isdigit():
                    port = int(v)

    ready_ok = False
    status_str = "unknown"
    if port is not None:
        rc_s, scs = run(["mfscli", "-H", args.master_host, "-n", "-SCS", "-p"], timeout=10)
        if rc_s == 0:
            for line in scs.splitlines():
                cols = line.split("\t")
                if len(cols) >= 13 and cols[0] == "chunkservers:" and cols[2] == str(port):
                    status_str = f"reg={cols[9]}, rem_status={cols[12]}, rem_chunks={cols[13]}"
                    if cols[9] == "0" and cols[12] == "READY":
                        ready_ok = True
                    break

    plan = [
        f"Check MooseFS status for port {port}: {status_str}",
        f"Stop chunkserver {cs_cfg}",
        f"Unmount {mnt}",
        f"Backup & comment out {mnt} in /etc/fstab",
        f"Archive {cs_cfg.name} & {hdd_cfg.name} -> {retired_dir}/",
    ]
    if args.dry_run:
        emit(True, f"Dry-run retire plan for {drive_id} (ready={ready_ok})", dry_run=True, ready=ready_ok, status=status_str, plan=plan)

    if not ready_ok and not args.force:
        emit(False, f"REFUSED: {drive_id} (port {port}) is NOT READY yet ({status_str}). Wait for evacuation to finish or pass --force.")

    if os.geteuid() != 0:
        emit(False, "Root privileges required to retire drive.")

    logs: list[str] = []
    if cs_cfg.is_file():
        rc, out = run(["mfschunkserver", "-c", str(cs_cfg), "stop"], timeout=25)
        logs.append(f"Stopped chunkserver ({rc}): {out.strip()}")
        time.sleep(1)

    for _ in range(4):
        rc_m, m_out = run(["findmnt", "-rn", "-o", "TARGET", "--mountpoint", mnt], timeout=5)
        if rc_m != 0 or not m_out.strip():
            break
        rc_u, u_out = run(["umount", mnt], timeout=20)
        if rc_u != 0:
            run(["umount", "-l", mnt], timeout=15)
        logs.append(f"Unmounted {mnt} (rc={rc_u}) {u_out.strip()}")

    comment_fstab_mount(mnt, f"evacuation complete ({status_str})", logs)
    retired_dir.mkdir(parents=True, exist_ok=True)
    for f in (cs_cfg, hdd_cfg):
        if f.is_file():
            dst = retired_dir / f.name
            shutil.move(str(f), str(dst))
            logs.append(f"Moved {f} -> {dst}")

    emit(True, f"{drive_id} cleanly retired and safe to physically remove!", drive_id=drive_id, logs=logs)


def cmd_chunkserver_ctl(args: argparse.Namespace) -> None:
    drive_id = validate_safe_id(args.drive_id)
    if args.action not in ("start", "stop", "reload"):
        emit(False, f"Invalid action: {args.action}")
    cs_cfg = Path(args.mfs_etc_dir or "/etc/mfs") / f"mfschunkserver-{drive_id}.cfg"
    if not cs_cfg.is_file():
        emit(False, f"Config not found: {cs_cfg}")
    if args.dry_run:
        emit(True, f"Dry-run: mfschunkserver -c {cs_cfg} {args.action}", dry_run=True, plan=[f"mfschunkserver -c {cs_cfg} {args.action}"])
    if os.geteuid() != 0:
        emit(False, "Root privileges required.")
    rc, out = run(["mfschunkserver", "-c", str(cs_cfg), args.action], timeout=30)
    emit(rc == 0, f"chunkserver {drive_id} {args.action} (rc={rc})", output=out)


def cmd_unmount_drive(args: argparse.Namespace) -> None:
    mnt = args.mount_path.rstrip("/")
    if not mnt.startswith("/") or mnt in PROTECTED_MOUNTS:
        emit(False, f"REFUSED: Cannot unmount protected path {mnt}")
    plan = [f"umount {mnt}"]
    if args.comment_fstab:
        plan.append(f"Backup /etc/fstab and comment out {mnt}")
    if args.dry_run:
        emit(True, f"Dry-run unmount plan for {mnt}", dry_run=True, plan=plan)
    if os.geteuid() != 0:
        emit(False, "Root privileges required.")
    logs: list[str] = []
    rc, out = run(["umount", mnt], timeout=25)
    logs.append(f"$ umount {mnt} -> rc={rc} {out.strip()}")
    if rc != 0:
        emit(False, f"Unmount failed for {mnt}: {out.strip()}", logs=logs)
    if args.comment_fstab:
        comment_fstab_mount(mnt, "unmounted via DriveDeck", logs)
    emit(True, f"Unmounted {mnt} cleanly.", logs=logs)


def cmd_mount_drive(args: argparse.Namespace) -> None:
    dev_real = validate_dev(args.device)
    mnt = args.mount_path.rstrip("/")
    if not mnt.startswith("/") or mnt in PROTECTED_MOUNTS:
        emit(False, f"Invalid mount path: {mnt}")
    plan = [f"mkdir -p {mnt}", f"mount -o rw,noatime {dev_real} {mnt}"]
    if args.dry_run:
        emit(True, f"Dry-run mount plan for {dev_real} -> {mnt}", dry_run=True, plan=plan)
    if os.geteuid() != 0:
        emit(False, "Root privileges required.")
    os.makedirs(mnt, exist_ok=True)
    rc, out = run(["mount", "-o", "rw,noatime", dev_real, mnt], timeout=25)
    emit(rc == 0, f"Mounted {dev_real} -> {mnt}" if rc == 0 else f"Mount failed: {out.strip()}", output=out)


# =============================================================================
# SAS / STORAGE FIRMWARE & DIAGNOSTICS STREAMING COMMANDS (LIVE CONSOLE OUTPUT)
# =============================================================================

def cmd_fw_inspect_all(args: argparse.Namespace) -> None:
    """Comprehensive live console dump of SAS HBAs, Expanders, Enclosures, and SCSI map."""
    log_line("=== DriveDeck SAS & Storage Firmware Inspection ===")
    log_line(f"Timestamp: {time.strftime('%Y-%m-%d %H:%M:%S')} | UID: {os.geteuid()}")
    log_line("")

    log_line("--- 1. SCSI Host / HBA Firmware Attributes (/sys/class/scsi_host) ---")
    found_hba = False
    for hdir in sorted(glob.glob("/sys/class/scsi_host/host*")):
        host = os.path.basename(hdir)
        attrs = {}
        for k in ("proc_name", "board_name", "board_assembly", "version_product", "version_fw", "version_bios", "version_mpi", "version_nvdata_persistent", "host_sas_address", "active_mode", "ioc_reset_count"):
            p = Path(hdir) / k
            if p.is_file():
                v = p.read_bytes().split(b"\x00", 1)[0].decode("utf-8", errors="ignore").strip()
                if v:
                    attrs[k] = v
        if attrs.get("version_fw") or attrs.get("proc_name") in ("mpt2sas", "mpt3sas", "megaraid_sas", "smartpqi", "hpsa"):
            found_hba = True
            log_line(f"[{host}] {attrs.get('board_name', attrs.get('version_product', 'HBA'))} (driver={attrs.get('proc_name', '?')})")
            for k, v in attrs.items():
                log_line(f"    {k:26s}: {v}")
    if not found_hba:
        log_line("(No SAS/RAID HBA hosts detected in /sys/class/scsi_host)")

    log_line("")
    log_line("--- 2. SAS Expanders (/sys/class/sas_expander) ---")
    exps = sorted(glob.glob("/sys/class/sas_expander/expander-*"))
    if exps:
        for e in exps:
            name = os.path.basename(e)
            vid = Path(f"{e}/vendor_id").read_text(errors="ignore").strip() if Path(f"{e}/vendor_id").exists() else ""
            pid = Path(f"{e}/product_id").read_text(errors="ignore").strip() if Path(f"{e}/product_id").exists() else ""
            rev = Path(f"{e}/product_rev").read_text(errors="ignore").strip() if Path(f"{e}/product_rev").exists() else ""
            addr = Path(f"/sys/class/sas_device/{name}/sas_address").read_text(errors="ignore").strip() if Path(f"/sys/class/sas_device/{name}/sas_address").exists() else ""
            log_line(f"  {name:14s} | {vid} {pid:18s} | FW: {rev:6s} | SAS Addr: {addr}")
    else:
        log_line("(No SAS expanders detected)")

    lsscsi_bin = find_tool("lsscsi")
    if lsscsi_bin:
        log_line("")
        log_line("--- 3. SCSI / Enclosure Device Map (lsscsi -g) ---")
        run_stream([lsscsi_bin, "-g"], timeout=20)

    # Run vendor HBA list commands if installed (requires root for PCI/ioctl)
    for label, tool_names, cli_args in (
        ("LSI SAS2 (sas2flash -listall)", ("sas2flash",), ["-listall"]),
        ("LSI SAS3 (sas3flash -listall)", ("sas3flash",), ["-listall"]),
        ("Broadcom StorCLI (show)", ("storcli", "storcli64", "perccli", "perccli64"), ["show"]),
    ):
        tb = find_tool(*tool_names)
        if tb:
            log_line("")
            log_line(f"--- 4. {label} ---")
            run_stream([tb, *cli_args], timeout=30)

    # Run sg_inq on every detected SES enclosure (type 13)
    sg_inq = find_tool("sg_inq")
    if sg_inq:
        encl_sgs = [
            f"/dev/{os.path.basename(d)}"
            for d in sorted(glob.glob("/sys/class/scsi_generic/sg*"))
            if Path(f"{d}/device/type").is_file() and Path(f"{d}/device/type").read_text(errors="ignore").strip() == "13"
        ]
        if encl_sgs:
            log_line("")
            log_line(f"--- 5. SCSI Inquiry on {len(encl_sgs)} SAS Enclosure(s) ---")
            for sg in encl_sgs:
                log_line(f"\n[Enclosure {sg}]")
                run_stream([sg_inq, sg], timeout=15)

    log_line("")
    log_line("=== Inspection Complete ===")
    sys.exit(0)


def cmd_fw_expander_ses(args: argparse.Namespace) -> None:
    """Query a SAS Expander / SES Enclosure via sg_inq + sg_ses."""
    sg_dev = validate_sg_enclosure(args.sg_dev)
    sg_inq = find_tool("sg_inq")
    sg_ses = find_tool("sg_ses")
    if not sg_inq and not sg_ses:
        log_line("[ERROR] sg3_utils (sg_inq / sg_ses) is not installed.")
        sys.exit(1)

    log_line(f"=== SAS Expander / SES Diagnostics for {sg_dev} ===")
    if sg_inq:
        log_line("\n--- Standard Inquiry (sg_inq) ---")
        run_stream([sg_inq, sg_dev], timeout=15)
        log_line("\n--- Device Identification VPD 0x83 ---")
        run_stream([sg_inq, "--page=0x83", sg_dev], timeout=15)
    if sg_ses:
        log_line("\n--- SES Configuration Page (sg_ses --page=cf) ---")
        run_stream([sg_ses, "--page=cf", sg_dev], timeout=20)
        log_line("\n--- SES Enclosure Status / Sensors (sg_ses --status) ---")
        run_stream([sg_ses, "--status", sg_dev], timeout=20)
    log_line("\n=== SES Diagnostics Complete ===")
    sys.exit(0)


def cmd_fw_fwupd_check(args: argparse.Namespace) -> None:
    """Check LVFS firmware devices and available updates via fwupdmgr."""
    fwupd = find_tool("fwupdmgr")
    if not fwupd:
        log_line("[ERROR] fwupdmgr (fwupd) is not installed.")
        sys.exit(1)
    log_line("=== LVFS Firmware Check (fwupdmgr) ===")
    if args.refresh:
        log_line("\n--- Refreshing LVFS Metadata ---")
        run_stream([fwupd, "refresh", "--force"], timeout=60)
    log_line("\n--- Detected Updatable Devices ---")
    run_stream([fwupd, "get-devices", "--no-unreported-check"], timeout=30)
    log_line("\n--- Available Firmware Updates ---")
    rc = run_stream([fwupd, "get-updates"], timeout=30)
    # fwupdmgr returns exit code 2 when "No updates available" — treat as clean info
    if rc == 2:
        log_line("[INFO] All LVFS-managed devices are up to date (no updates available).")
        sys.exit(0)
    sys.exit(rc)


def cmd_fw_flash_hba(args: argparse.Namespace) -> None:
    """Flash Broadcom/LSI SAS HBA firmware via sas2flash, sas3flash, or storcli."""
    fw_path, fw_size, fw_sha = verify_firmware_file(args.fw_file)
    bios_path = None
    if args.bios_file:
        bios_path, bios_size, bios_sha = verify_firmware_file(args.bios_file)
    else:
        bios_size, bios_sha = 0, ""

    tool_choice = (args.tool or "auto").lower()
    if tool_choice == "auto":
        for cand in ("sas2flash", "sas3flash", "storcli", "storcli64", "perccli", "perccli64"):
            p = find_tool(cand)
            if p:
                tool_bin = p
                tool_kind = "storcli" if ("storcli" in cand or "perccli" in cand) else cand
                break
        else:
            log_line("[ERROR] None of sas2flash, sas3flash, storcli, or perccli are installed on this host.")
            log_line("Install the vendor tool matching your HBA (e.g. Broadcom P20 sas2flash for SAS2116/9201-16e, sas3flash for SAS3008, storcli for MegaRAID/9400/9500).")
            sys.exit(1)
    elif tool_choice in ("sas2flash", "sas3flash"):
        tool_bin = find_tool(tool_choice)
        tool_kind = tool_choice
        if not tool_bin:
            log_line(f"[ERROR] Requested HBA flash tool '{tool_choice}' is not installed.")
            sys.exit(1)
    elif tool_choice in ("storcli", "perccli"):
        tool_bin = find_tool("storcli", "storcli64", "perccli", "perccli64")
        tool_kind = "storcli"
        if not tool_bin:
            log_line("[ERROR] StorCLI / PERCCLI is not installed.")
            sys.exit(1)
    else:
        log_line(f"[ERROR] Unsupported HBA tool: {tool_choice}")
        sys.exit(1)

    ctrl = str(args.controller)
    if not ctrl.isdigit():
        log_line(f"[ERROR] Controller index must be a non-negative integer, got: {ctrl}")
        sys.exit(1)

    cmds: list[list[str]] = []
    if tool_kind in ("sas2flash", "sas3flash"):
        cmds.append([tool_bin, "-c", ctrl, "-list"])
        flash_cmd = [tool_bin, "-c", ctrl]
        if args.advanced:
            flash_cmd.append("-o")
        flash_cmd.extend(["-f", str(fw_path)])
        if bios_path:
            flash_cmd.extend(["-b", str(bios_path)])
        cmds.append(flash_cmd)
        cmds.append([tool_bin, "-c", ctrl, "-list"])
    else:
        # StorCLI / PERCCLI controller firmware download
        cmds.append([tool_bin, f"/c{ctrl}", "show", "all"])
        cmds.append([tool_bin, f"/c{ctrl}", "download", f"file={fw_path}"])

    evacs = check_active_mfs_evacuations(args.mfs_etc_dir)
    log_line("=== SAS HBA Firmware Flash Plan ===")
    log_line(f"Controller Index : {ctrl}")
    log_line(f"Flash Tool       : {tool_bin} ({tool_kind})")
    log_line(f"Firmware File    : {fw_path} ({fw_size:,} bytes)")
    log_line(f"Firmware SHA-256 : {fw_sha}")
    if bios_path:
        log_line(f"BIOS ROM File    : {bios_path} ({bios_size:,} bytes | SHA-256: {bios_sha[:16]}...)")
    if evacs:
        log_line(f"[WARNING] Active MooseFS evacuation(s) detected: {', '.join(evacs)}")
        log_line("          Flashing an HBA resets the SAS controller and will interrupt active disk I/O!")
    log_line("")
    log_line("Planned Commands:")
    for i, c in enumerate(cmds, 1):
        log_line(f"  {i}. {' '.join(shlex.quote(x) for x in c)}")

    if args.dry_run:
        log_line("\n[DRY-RUN] Verification complete. No changes were written to hardware.")
        sys.exit(0)

    if evacs and not args.force:
        log_line("\n[REFUSED] Active MooseFS evacuation in progress. Wait for evacuation to finish or pass --force.")
        sys.exit(1)
    if os.geteuid() != 0:
        log_line("\n[ERROR] Root privileges are required to flash HBA firmware.")
        sys.exit(1)

    log_line("\n=== Starting HBA Firmware Flash (DO NOT POWER OFF) ===")
    for c in cmds:
        rc = run_stream(c, timeout=300)
        if rc != 0:
            log_line(f"\n[ERROR] Command failed with exit code {rc}. Stopping immediately.")
            sys.exit(rc)
    log_line("\n=== HBA Firmware Flash Completed Successfully! A cold reboot is recommended. ===")
    sys.exit(0)


def cmd_fw_flash_expander(args: argparse.Namespace) -> None:
    """Flash a SAS Expander / SES Enclosure via sg_write_buffer."""
    sg_dev = validate_sg_enclosure(args.sg_dev)
    fw_path, fw_size, fw_sha = verify_firmware_file(args.fw_file)
    sg_wb = find_tool("sg_write_buffer")
    sg_inq = find_tool("sg_inq")
    if not sg_wb:
        log_line("[ERROR] sg_write_buffer (sg3_utils) is not installed.")
        sys.exit(1)

    mode_map = {
        "dmc_offs": "dmc_offs",             # Mode 7: download microcode with offsets and activate
        "dmc": "dmc",                       # Mode 5: download microcode single-shot and activate
        "dmc_offs_defer": "dmc_offs_defer", # Mode 0xe: download with offsets and defer (+ activate_mc)
    }
    mode = mode_map.get(args.mode)
    if not mode:
        log_line(f"[ERROR] Unsupported sg_write_buffer mode: {args.mode}")
        sys.exit(1)

    bpw = int(args.bpw)
    if bpw not in (0, 4096, 8192, 16384, 32768, 65536):
        log_line(f"[ERROR] Unsupported buffer chunk size (--bpw): {bpw}")
        sys.exit(1)

    cmds: list[list[str]] = []
    if sg_inq:
        cmds.append([sg_inq, sg_dev])
    wb_cmd = [sg_wb, f"--mode={mode}", f"--in={fw_path}", "--verbose"]
    if bpw > 0 and mode != "dmc":
        wb_cmd.append(f"--bpw={bpw}")
    wb_cmd.append(sg_dev)
    cmds.append(wb_cmd)
    if mode == "dmc_offs_defer" and args.activate:
        cmds.append([sg_wb, "--mode=activate_mc", "--verbose", sg_dev])
    if sg_inq:
        cmds.append([sg_inq, sg_dev])

    evacs = check_active_mfs_evacuations(args.mfs_etc_dir)
    log_line("=== SAS Expander / Enclosure Firmware Flash Plan ===")
    log_line(f"Target Enclosure : {sg_dev} (verified SCSI type 13 SES enclosure)")
    log_line(f"Write Buffer Mode: {mode}" + (" + activate_mc" if (mode == "dmc_offs_defer" and args.activate) else ""))
    log_line(f"Chunk Size (bpw) : {bpw or 'auto/single-shot'}")
    log_line(f"Firmware Image   : {fw_path} ({fw_size:,} bytes)")
    log_line(f"Firmware SHA-256 : {fw_sha}")
    if evacs:
        log_line(f"[WARNING] Active MooseFS evacuation(s) detected: {', '.join(evacs)}")
        log_line("          Flashing a SAS expander may reset attached PHYs and disrupt active drives!")
    log_line("")
    log_line("Planned Commands:")
    for i, c in enumerate(cmds, 1):
        log_line(f"  {i}. {' '.join(shlex.quote(x) for x in c)}")

    if args.dry_run:
        log_line("\n[DRY-RUN] Verification complete. No firmware data was sent to the expander.")
        sys.exit(0)

    if evacs and not args.force:
        log_line("\n[REFUSED] Active MooseFS evacuation in progress. Wait for evacuation to finish or pass --force.")
        sys.exit(1)
    if os.geteuid() != 0:
        log_line("\n[ERROR] Root privileges are required to flash SAS expander firmware.")
        sys.exit(1)

    log_line("\n=== Starting SAS Expander Firmware Update (DO NOT POWER OFF) ===")
    for c in cmds:
        rc = run_stream(c, timeout=300)
        if rc != 0:
            log_line(f"\n[ERROR] Expander firmware step failed (rc={rc}).")
            sys.exit(rc)
    log_line("\n=== Expander Firmware Update Complete! A power cycle may be required for new firmware to activate. ===")
    sys.exit(0)


def cmd_fw_flash_drive(args: argparse.Namespace) -> None:
    """Flash SAS, SATA, or NVMe drive firmware via sg_write_buffer, hdparm, nvme-cli, or openSeaChest."""
    dev_real = validate_dev(args.device)
    fw_path, fw_size, fw_sha = verify_firmware_file(args.fw_file)

    protected = is_protected_disk(dev_real)
    if protected and not args.force:
        log_line(f"[REFUSED] {dev_real} hosts a protected OS filesystem ({protected}). Pass --force only if you know this drive supports online firmware updates.")
        sys.exit(1)

    rc_m, m_out = run(["lsblk", "-no", "MOUNTPOINTS", dev_real], timeout=8)
    active_mounts = [ln.strip() for ln in m_out.splitlines() if ln.strip()] if rc_m == 0 else []
    if active_mounts and not args.allow_online:
        log_line(f"[REFUSED] {dev_real} has active mount(s): {', '.join(active_mounts)}.")
        log_line("          Unmount/evacuate the drive first, or check 'Allow Online Update' if your vendor firmware supports deferred/online activation.")
        sys.exit(1)

    method = (args.method or "auto").lower()
    is_nvme = os.path.basename(dev_real).startswith("nvme")
    if method == "auto":
        if is_nvme:
            method = "nvme"
        else:
            rc_t, tran_out = run(["lsblk", "-dn", "-o", "TRAN", dev_real], timeout=6)
            tran = tran_out.strip().lower() if rc_t == 0 else ""
            if tran == "sas":
                method = "sg_write_buffer"
            else:
                method = "hdparm"

    cmds: list[list[str]] = []
    if method == "nvme":
        nvme_bin = find_tool("nvme")
        if not nvme_bin:
            log_line("[ERROR] nvme-cli ('nvme') is not installed.")
            sys.exit(1)
        slot = str(args.nvme_slot)
        if not slot.isdigit() or not (0 <= int(slot) <= 7):
            log_line(f"[ERROR] Invalid NVMe firmware slot (0..7): {slot}")
            sys.exit(1)
        cmds.append([nvme_bin, "fw-log", dev_real])
        cmds.append([nvme_bin, "fw-download", dev_real, f"--fw={fw_path}"])
        cmds.append([nvme_bin, "fw-commit", dev_real, f"--slot={slot}", "--action=1"])
        cmds.append([nvme_bin, "fw-log", dev_real])
    elif method == "sg_write_buffer":
        sg_wb = find_tool("sg_write_buffer")
        sg_inq = find_tool("sg_inq")
        if not sg_wb:
            log_line("[ERROR] sg_write_buffer (sg3_utils) is not installed.")
            sys.exit(1)
        if sg_inq:
            cmds.append([sg_inq, dev_real])
        cmds.append([sg_wb, "--mode=dmc_offs", "--bpw=4096", f"--in={fw_path}", "--verbose", dev_real])
        if sg_inq:
            cmds.append([sg_inq, dev_real])
    elif method == "hdparm":
        hdparm_bin = find_tool("hdparm")
        if not hdparm_bin:
            log_line("[ERROR] hdparm is not installed.")
            sys.exit(1)
        cmds.append([hdparm_bin, "-I", dev_real])
        cmds.append([
            hdparm_bin,
            "--yes-i-know-what-i-am-doing",
            "--please-destroy-my-drive",
            "--fwdownload-mode7",
            str(fw_path),
            dev_real,
        ])
    elif method == "openseachest":
        osc = find_tool("openSeaChest_Firmware")
        if not osc:
            log_line("[ERROR] openSeaChest_Firmware is not installed.")
            sys.exit(1)
        cmds.append([osc, "-d", dev_real, "--fwdlInfo"])
        cmds.append([osc, "-d", dev_real, "--downloadFW", str(fw_path), "--downloadMode", "segmented"])
    else:
        log_line(f"[ERROR] Unsupported drive firmware method: {method}")
        sys.exit(1)

    log_line("=== Drive Firmware Update Plan ===")
    log_line(f"Target Drive     : {dev_real}")
    log_line(f"Method           : {method}")
    log_line(f"Firmware File    : {fw_path} ({fw_size:,} bytes)")
    log_line(f"Firmware SHA-256 : {fw_sha}")
    if active_mounts:
        log_line(f"[WARNING] Mounted online: {', '.join(active_mounts)}")
    log_line("")
    log_line("Planned Commands:")
    for i, c in enumerate(cmds, 1):
        log_line(f"  {i}. {' '.join(shlex.quote(x) for x in c)}")

    if args.dry_run:
        log_line("\n[DRY-RUN] Verification complete. No firmware was written to the drive.")
        sys.exit(0)

    if os.geteuid() != 0:
        log_line("\n[ERROR] Root privileges are required to update drive firmware.")
        sys.exit(1)

    log_line("\n=== Starting Drive Firmware Update (DO NOT INTERRUPT) ===")
    for c in cmds:
        rc = run_stream(c, timeout=300)
        if rc != 0:
            log_line(f"\n[ERROR] Drive firmware step failed (rc={rc}).")
            sys.exit(rc)
    log_line("\n=== Drive Firmware Update Complete! ===")
    sys.exit(0)


def cmd_fw_sg_format(args: argparse.Namespace) -> None:
    """Reformat an enterprise SAS drive from 520B/528B sectors to 512B/4096B using sg_format."""
    dev_real = validate_dev(args.device)
    protected = is_protected_disk(dev_real)
    if protected:
        log_line(f"[REFUSED] {dev_real} is a protected OS/system disk ({protected})!")
        sys.exit(1)

    rc_m, m_out = run(["lsblk", "-no", "MOUNTPOINTS", dev_real], timeout=8)
    if rc_m == 0 and m_out.strip():
        log_line(f"[REFUSED] {dev_real} has active mount(s): {m_out.strip()}. Unmount first!")
        sys.exit(1)

    size = int(args.sector_size)
    if size not in (512, 4096):
        log_line(f"[ERROR] Target sector size must be 512 or 4096, got {size}")
        sys.exit(1)

    sg_fmt = find_tool("sg_format")
    sg_cap = find_tool("sg_readcap")
    if not sg_fmt:
        log_line("[ERROR] sg_format (sg3_utils) is not installed.")
        sys.exit(1)

    cmd = [sg_fmt, "--format", f"--size={size}", "--verbose"]
    if args.fmtpinfo_zero:
        cmd.append("--fmtpinfo=0")
    cmd.append(dev_real)

    log_line("=== Enterprise SAS Low-Level Sector Reformat (sg_format) ===")
    log_line(f"Target Drive     : {dev_real}")
    log_line(f"Target Sector Sz : {size} bytes (ERASES ENTIRE DRIVE — may take hours on multi-TB drives!)")
    log_line(f"Disable T10 PI   : {'Yes (--fmtpinfo=0)' if args.fmtpinfo_zero else 'No'}")
    log_line(f"Command          : {' '.join(shlex.quote(x) for x in cmd)}")

    if args.dry_run:
        if sg_cap and os.geteuid() == 0:
            log_line("\n--- Current Sector Geometry ---")
            run_stream([sg_cap, dev_real], timeout=15)
        log_line("\n[DRY-RUN] Ready. Executing this will LOW-LEVEL FORMAT and ERASE all data on the drive.")
        sys.exit(0)

    if os.geteuid() != 0:
        log_line("\n[ERROR] Root privileges are required for sg_format.")
        sys.exit(1)

    log_line("\n=== Starting Low-Level SAS Sector Format (streaming live progress...) ===")
    rc = run_stream(cmd, timeout=None)
    if rc != 0:
        log_line(f"\n[ERROR] sg_format failed with exit code {rc}.")
        sys.exit(rc)
    log_line("\n=== sg_format Completed! Rescanning block device geometry... ===")
    rescan = Path(f"/sys/block/{os.path.basename(dev_real)}/device/rescan")
    if rescan.is_file():
        try:
            rescan.write_text("1\n")
            log_line(f"Triggered kernel rescan on {rescan}")
        except Exception as exc:
            log_line(f"Could not trigger rescan: {exc}")
    sys.exit(0)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="DriveDeck privileged drive & MooseFS helper")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_smart = sub.add_parser("smart-scan")
    p_smart.add_argument("--device", required=True, help="Device path (/dev/sdX) or 'all'")
    p_smart.set_defaults(func=cmd_smart_scan)

    p_test = sub.add_parser("smart-selftest")
    p_test.add_argument("--device", required=True)
    p_test.add_argument("--test-type", default="short", choices=["short", "long", "conveyance"])
    p_test.set_defaults(func=cmd_smart_selftest)

    p_add = sub.add_parser("add-drive")
    p_add.add_argument("--device", required=True)
    p_add.add_argument("--target", choices=["moosefs", "standalone"], required=True)
    p_add.add_argument("--action", choices=["format", "adopt"], default="format")
    p_add.add_argument("--fstype", default="xfs")
    p_add.add_argument("--label", default="")
    p_add.add_argument("--drive-id", default="")
    p_add.add_argument("--mount-path", default="")
    p_add.add_argument("--port", default="")
    p_add.add_argument("--master-host", default="127.0.0.1")
    p_add.add_argument("--mfs-etc-dir", default="/etc/mfs")
    p_add.add_argument("--mfs-mount-base", default="/mnt/mfsdrvs")
    p_add.add_argument("--mfs-data-base", default="/var/lib/mfs")
    p_add.add_argument("--mfs-user", default="mfs")
    p_add.add_argument("--mfs-group", default="mfs")
    p_add.add_argument("--leave-space", default="50GiB")
    p_add.add_argument("--nice-level", type=int, default=5)
    p_add.add_argument("--fsync", action="store_true")
    p_add.add_argument("--add-fstab", action="store_true")
    p_add.add_argument("--force", action="store_true")
    p_add.add_argument("--dry-run", action="store_true")
    p_add.set_defaults(func=cmd_add_drive)

    p_ev = sub.add_parser("evacuate-drive")
    p_ev.add_argument("--drive-id", required=True)
    p_ev.add_argument("--mfs-etc-dir", default="/etc/mfs")
    p_ev.add_argument("--dry-run", action="store_true")
    p_ev.set_defaults(func=cmd_evacuate_drive)

    p_ret = sub.add_parser("retire-drive")
    p_ret.add_argument("--drive-id", required=True)
    p_ret.add_argument("--master-host", default="127.0.0.1")
    p_ret.add_argument("--mfs-etc-dir", default="/etc/mfs")
    p_ret.add_argument("--mfs-mount-base", default="/mnt/mfsdrvs")
    p_ret.add_argument("--force", action="store_true")
    p_ret.add_argument("--dry-run", action="store_true")
    p_ret.set_defaults(func=cmd_retire_drive)

    p_cs = sub.add_parser("chunkserver-ctl")
    p_cs.add_argument("--drive-id", required=True)
    p_cs.add_argument("--action", choices=["start", "stop", "reload"], required=True)
    p_cs.add_argument("--mfs-etc-dir", default="/etc/mfs")
    p_cs.add_argument("--dry-run", action="store_true")
    p_cs.set_defaults(func=cmd_chunkserver_ctl)

    p_um = sub.add_parser("unmount-drive")
    p_um.add_argument("--mount-path", required=True)
    p_um.add_argument("--comment-fstab", action="store_true")
    p_um.add_argument("--dry-run", action="store_true")
    p_um.set_defaults(func=cmd_unmount_drive)

    p_mt = sub.add_parser("mount-drive")
    p_mt.add_argument("--device", required=True)
    p_mt.add_argument("--mount-path", required=True)
    p_mt.add_argument("--dry-run", action="store_true")
    p_mt.set_defaults(func=cmd_mount_drive)

    # --- SAS & Storage Firmware Streaming Subcommands ---
    p_fwi = sub.add_parser("fw-inspect-all")
    p_fwi.set_defaults(func=cmd_fw_inspect_all)

    p_fws = sub.add_parser("fw-expander-ses")
    p_fws.add_argument("--sg-dev", required=True)
    p_fws.set_defaults(func=cmd_fw_expander_ses)

    p_fwu = sub.add_parser("fw-fwupd-check")
    p_fwu.add_argument("--refresh", action="store_true")
    p_fwu.set_defaults(func=cmd_fw_fwupd_check)

    p_fwh = sub.add_parser("fw-flash-hba")
    p_fwh.add_argument("--controller", default="0")
    p_fwh.add_argument("--tool", default="auto", choices=["auto", "sas2flash", "sas3flash", "storcli", "perccli"])
    p_fwh.add_argument("--fw-file", required=True)
    p_fwh.add_argument("--bios-file", default="")
    p_fwh.add_argument("--advanced", action="store_true")
    p_fwh.add_argument("--mfs-etc-dir", default="/etc/mfs")
    p_fwh.add_argument("--force", action="store_true")
    p_fwh.add_argument("--dry-run", action="store_true")
    p_fwh.set_defaults(func=cmd_fw_flash_hba)

    p_fwe = sub.add_parser("fw-flash-expander")
    p_fwe.add_argument("--sg-dev", required=True)
    p_fwe.add_argument("--fw-file", required=True)
    p_fwe.add_argument("--mode", default="dmc_offs", choices=["dmc_offs", "dmc", "dmc_offs_defer"])
    p_fwe.add_argument("--bpw", type=int, default=4096)
    p_fwe.add_argument("--activate", action="store_true")
    p_fwe.add_argument("--mfs-etc-dir", default="/etc/mfs")
    p_fwe.add_argument("--force", action="store_true")
    p_fwe.add_argument("--dry-run", action="store_true")
    p_fwe.set_defaults(func=cmd_fw_flash_expander)

    p_fwd = sub.add_parser("fw-flash-drive")
    p_fwd.add_argument("--device", required=True)
    p_fwd.add_argument("--fw-file", required=True)
    p_fwd.add_argument("--method", default="auto", choices=["auto", "sg_write_buffer", "hdparm", "nvme", "openseachest"])
    p_fwd.add_argument("--nvme-slot", type=int, default=1)
    p_fwd.add_argument("--allow-online", action="store_true")
    p_fwd.add_argument("--force", action="store_true")
    p_fwd.add_argument("--dry-run", action="store_true")
    p_fwd.set_defaults(func=cmd_fw_flash_drive)

    p_sgf = sub.add_parser("fw-sg-format")
    p_sgf.add_argument("--device", required=True)
    p_sgf.add_argument("--sector-size", type=int, default=512, choices=[512, 4096])
    p_sgf.add_argument("--fmtpinfo-zero", action="store_true")
    p_sgf.add_argument("--dry-run", action="store_true")
    p_sgf.set_defaults(func=cmd_fw_sg_format)

    return ap


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
