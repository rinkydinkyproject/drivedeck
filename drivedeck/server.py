"""DriveDeck Async HTTP + WebSocket Server (aiohttp)."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

from aiohttp import WSMsgType, web

from . import __version__
from .collectors.firmware import collect_firmware_inventory
from .collectors.smart import cache_smart_result, get_cached_smart
from .collectors.system import sample_sas_phy_deltas
from .config import detect_moosefs_available, load_config, save_config
from .state import collect_full_snapshot, collect_logs

STATIC_DIR = Path(__file__).parent / "static"
HELPER_PATH = Path(__file__).parent / "actions" / "helper.py"
SYSTEM_HELPER_BIN = Path("/usr/lib/drivedeck/drivedeck-helper")


def resolve_helper_cmd(helper_args: list[str], needs_root: bool) -> tuple[list[str] | None, str | None]:
    """Build helper command, preferring installed Polkit-policy binary when present."""
    if SYSTEM_HELPER_BIN.is_file() and os.access(SYSTEM_HELPER_BIN, os.X_OK):
        cmd = [str(SYSTEM_HELPER_BIN), *helper_args]
    else:
        py = sys.executable or "/usr/bin/python3"
        cmd = [py, "-u", str(HELPER_PATH), *helper_args]

    if needs_root and os.geteuid() != 0:
        if shutil.which("pkexec"):
            cmd = ["pkexec", *cmd]
        else:
            return None, "Privileged action requires root or pkexec (Polkit). Start DriveDeck with sudo or install polkit."
    return cmd, None


class DriveDeckApp:
    def __init__(self, cfg: dict[str, Any]):
        self.cfg = cfg
        self.latest_snapshot: dict[str, Any] | None = None
        self.ws_clients: set[web.WebSocketResponse] = set()
        self._poll_task: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()
        self.console_jobs: dict[str, dict[str, Any]] = {}
        self.console_job_order: list[str] = []
        self._console_procs: dict[str, asyncio.subprocess.Process] = {}
        self._console_tasks: set[asyncio.Task[None]] = set()

    async def broadcast_ws(self, message: dict[str, Any]) -> None:
        if not self.ws_clients:
            return
        payload = json.dumps(message)
        dead = []
        for ws in list(self.ws_clients):
            try:
                await ws.send_str(payload)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.ws_clients.discard(ws)

    async def refresh_snapshot(self) -> dict[str, Any]:
        async with self._lock:
            snap = await asyncio.to_thread(collect_full_snapshot, self.cfg)
            self.latest_snapshot = snap
            return snap

    async def broadcast_loop(self) -> None:
        while True:
            try:
                snap = await self.refresh_snapshot()
                await self.broadcast_ws({"type": "snapshot", "data": snap})
            except asyncio.CancelledError:
                break
            except Exception as exc:
                print(f"[DriveDeck] Poll error: {exc}", file=sys.stderr)
            interval = max(2, min(int(self.cfg.get("poll_interval_sec", 4)), 60))
            await asyncio.sleep(interval)

    async def run_helper(self, helper_args: list[str], needs_root: bool = True) -> dict[str, Any]:
        """Run privileged helper directly (if root) or via pkexec (native GUI auth prompt)."""
        cmd, err = resolve_helper_cmd(helper_args, needs_root=needs_root)
        if err or not cmd:
            return {"ok": False, "message": err or "Helper unavailable"}

        def _exec() -> tuple[int, str, str]:
            p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=240)
            return p.returncode, p.stdout, p.stderr

        rc, stdout, stderr = await asyncio.to_thread(_exec)
        raw = stdout.strip()
        try:
            data = json.loads(raw) if raw else None
        except Exception:
            data = None
        if isinstance(data, dict):
            return data
        if rc == 126 or rc == 127:
            return {"ok": False, "message": "Authorization cancelled or pkexec denied.", "stderr": stderr.strip()}
        return {
            "ok": rc == 0,
            "message": stderr.strip() or raw or f"Helper exited with code {rc}",
            "stdout": raw,
            "stderr": stderr.strip(),
        }

    # --- HTTP Handlers ---

    async def handle_index(self, request: web.Request) -> web.FileResponse:
        return web.FileResponse(STATIC_DIR / "index.html")

    async def handle_state(self, request: web.Request) -> web.Response:
        force = request.query.get("refresh") == "1"
        if self.latest_snapshot is None or force:
            snap = await self.refresh_snapshot()
        else:
            snap = self.latest_snapshot
        return web.json_response(snap)

    async def handle_logs(self, request: web.Request) -> web.Response:
        mfs_on = detect_moosefs_available(self.cfg)
        logs = await asyncio.to_thread(collect_logs, mfs_on)
        return web.json_response(logs)

    async def handle_sas_catch(self, request: web.Request) -> web.Response:
        dur = float(request.query.get("seconds", "5"))
        res = await asyncio.to_thread(sample_sas_phy_deltas, dur)
        return web.json_response({"ok": True, "seconds": dur, "hits": res})

    async def handle_config_get(self, request: web.Request) -> web.Response:
        return web.json_response({"ok": True, "config": self.cfg})

    async def handle_config_post(self, request: web.Request) -> web.Response:
        body = await request.json()
        self.cfg = save_config(body)
        snap = await self.refresh_snapshot()
        return web.json_response({"ok": True, "config": self.cfg, "snapshot": snap})

    async def handle_smart_detail(self, request: web.Request) -> web.Response:
        dev = request.query.get("device", "")
        live = request.query.get("live") == "1"
        if not dev.startswith("/dev/"):
            return web.json_response({"ok": False, "message": "Invalid device"}, status=400)
        if not live:
            parsed, raw = get_cached_smart(dev)
            if raw:
                return web.json_response({"ok": True, "device": dev, "parsed": parsed, "raw": raw, "cached": True})
        res = await self.run_helper(["smart-scan", "--device", dev], needs_root=True)
        if res.get("ok") and res.get("raw"):
            parsed = cache_smart_result(dev, res["raw"])
            res["parsed"] = parsed
            await self.refresh_snapshot()
        return web.json_response(res)

    async def handle_smart_scan_all(self, request: web.Request) -> web.Response:
        res = await self.run_helper(["smart-scan", "--device", "all"], needs_root=True)
        if res.get("ok") and isinstance(res.get("results"), dict):
            for dp, entry in res["results"].items():
                if entry.get("raw"):
                    cache_smart_result(dp, entry["raw"])
            await self.refresh_snapshot()
        return web.json_response({"ok": res.get("ok", False), "message": res.get("message", "")})

    async def handle_smart_selftest(self, request: web.Request) -> web.Response:
        body = await request.json()
        dev = body.get("device", "")
        ttype = body.get("test_type", "short")
        res = await self.run_helper(["smart-selftest", "--device", dev, "--test-type", ttype], needs_root=True)
        return web.json_response(res)

    async def handle_add_drive(self, request: web.Request) -> web.Response:
        body = await request.json()
        dry_run = bool(body.get("dry_run", True))
        args = [
            "add-drive",
            "--device", str(body.get("device", "")),
            "--target", str(body.get("target", "standalone")),
            "--action", str(body.get("action", "format")),
            "--cs-mode", str(body.get("cs_mode", "dedicated")),
            "--pool-cs-id", str(body.get("pool_cs_id", "")),
            "--pool-name", str(body.get("pool_name", "")),
            "--labels", str(body.get("labels", "")),
            "--sclass-name", str(body.get("sclass_name", "")),
            "--sclass-keep", str(body.get("sclass_keep", "")),
            "--sclass-mode", str(body.get("sclass_mode", "strict")),
            "--sclass-desc", str(body.get("sclass_desc", "")),
            "--mfs-client-mount", str(body.get("mfs_client_mount") or self.cfg.get("mfs_client_mount", "/mnt/mfs")),
            "--fstype", str(body.get("fstype", "xfs")),
            "--label", str(body.get("label", "")),
            "--drive-id", str(body.get("drive_id", "")),
            "--mount-path", str(body.get("mount_path", "")),
            "--port", str(body.get("port", "")),
            "--master-host", str(body.get("master_host") or self.cfg.get("master_host", "127.0.0.1")),
            "--mfs-etc-dir", str(self.cfg.get("mfs_etc_dir", "/etc/mfs")),
            "--mfs-mount-base", str(self.cfg.get("mfs_mount_base", "/mnt/mfsdrvs")),
            "--mfs-data-base", str(self.cfg.get("mfs_data_base", "/var/lib/mfs")),
            "--mfs-user", str(self.cfg.get("mfs_user", "mfs")),
            "--mfs-group", str(self.cfg.get("mfs_group", "mfs")),
            "--leave-space", str(body.get("leave_space") or self.cfg.get("default_leave_space", "50GiB")),
            "--nice-level", str(body.get("nice_level", self.cfg.get("default_nice_level", 5))),
        ]
        if body.get("sclass_create", False):
            args.append("--sclass-create")
        if body.get("fsync", True):
            args.append("--fsync")
        if body.get("add_fstab", True):
            args.append("--add-fstab")
        if body.get("force", False):
            args.append("--force")
        if dry_run:
            args.append("--dry-run")

        # Dry-run runs without prompting for password!
        res = await self.run_helper(args, needs_root=not dry_run)
        if not dry_run and res.get("ok"):
            await self.refresh_snapshot()
        return web.json_response(res)

    async def handle_evacuate(self, request: web.Request) -> web.Response:
        body = await request.json()
        dry_run = bool(body.get("dry_run", True))
        args = [
            "evacuate-drive",
            "--drive-id", str(body.get("drive_id", "")),
            "--cs-id", str(body.get("cs_id", "")),
            "--mount-path", str(body.get("mount_path", "")),
            "--mfs-etc-dir", str(self.cfg.get("mfs_etc_dir", "/etc/mfs")),
        ]
        if dry_run:
            args.append("--dry-run")
        res = await self.run_helper(args, needs_root=not dry_run)
        if not dry_run and res.get("ok"):
            await self.refresh_snapshot()
        return web.json_response(res)

    async def handle_retire(self, request: web.Request) -> web.Response:
        body = await request.json()
        dry_run = bool(body.get("dry_run", True))
        args = [
            "retire-drive",
            "--drive-id", str(body.get("drive_id", "")),
            "--cs-id", str(body.get("cs_id", "")),
            "--mount-path", str(body.get("mount_path", "")),
            "--master-host", str(self.cfg.get("master_host", "127.0.0.1")),
            "--mfs-etc-dir", str(self.cfg.get("mfs_etc_dir", "/etc/mfs")),
            "--mfs-mount-base", str(self.cfg.get("mfs_mount_base", "/mnt/mfsdrvs")),
        ]
        if body.get("force", False):
            args.append("--force")
        if dry_run:
            args.append("--dry-run")
        res = await self.run_helper(args, needs_root=not dry_run)
        if not dry_run and res.get("ok"):
            await self.refresh_snapshot()
        return web.json_response(res)

    async def handle_chunkserver_ctl(self, request: web.Request) -> web.Response:
        body = await request.json()
        dry_run = bool(body.get("dry_run", False))
        args = [
            "chunkserver-ctl",
            "--drive-id", str(body.get("drive_id", "")),
            "--action", str(body.get("action", "reload")),
            "--mfs-etc-dir", str(self.cfg.get("mfs_etc_dir", "/etc/mfs")),
        ]
        if dry_run:
            args.append("--dry-run")
        res = await self.run_helper(args, needs_root=not dry_run)
        if not dry_run and res.get("ok"):
            await self.refresh_snapshot()
        return web.json_response(res)

    async def handle_chunkserver_labels(self, request: web.Request) -> web.Response:
        body = await request.json()
        dry_run = bool(body.get("dry_run", True))
        args = [
            "chunkserver-labels",
            "--cs-id", str(body.get("cs_id", "")),
            "--labels", str(body.get("labels", "")),
            "--mfs-etc-dir", str(self.cfg.get("mfs_etc_dir", "/etc/mfs")),
        ]
        if dry_run:
            args.append("--dry-run")
        res = await self.run_helper(args, needs_root=not dry_run)
        if not dry_run and res.get("ok"):
            await self.refresh_snapshot()
        return web.json_response(res)

    async def handle_sclass_manage(self, request: web.Request) -> web.Response:
        body = await request.json()
        dry_run = bool(body.get("dry_run", True))
        args = [
            "sclass-manage",
            "--action", str(body.get("action", "create")),
            "--name", str(body.get("name", "")),
            "--keep-expr", str(body.get("keep_expr", "")),
            "--create-expr", str(body.get("create_expr", "")),
            "--arch-expr", str(body.get("arch_expr", "")),
            "--labels-mode", str(body.get("labels_mode", "strict")),
            "--desc", str(body.get("desc", "")),
            "--mfs-client-mount", str(body.get("mfs_client_mount") or self.cfg.get("mfs_client_mount", "/mnt/mfs")),
        ]
        if dry_run:
            args.append("--dry-run")
        res = await self.run_helper(args, needs_root=not dry_run)
        if not dry_run and res.get("ok"):
            await self.refresh_snapshot()
        return web.json_response(res)

    async def handle_unmount(self, request: web.Request) -> web.Response:
        body = await request.json()
        dry_run = bool(body.get("dry_run", True))
        args = ["unmount-drive", "--mount-path", str(body.get("mount_path", ""))]
        if body.get("comment_fstab", False):
            args.append("--comment-fstab")
        if dry_run:
            args.append("--dry-run")
        res = await self.run_helper(args, needs_root=not dry_run)
        if not dry_run and res.get("ok"):
            await self.refresh_snapshot()
        return web.json_response(res)

    async def handle_mount(self, request: web.Request) -> web.Response:
        body = await request.json()
        dry_run = bool(body.get("dry_run", True))
        args = [
            "mount-drive",
            "--device", str(body.get("device", "")),
            "--mount-path", str(body.get("mount_path", "")),
        ]
        if dry_run:
            args.append("--dry-run")
        res = await self.run_helper(args, needs_root=not dry_run)
        if not dry_run and res.get("ok"):
            await self.refresh_snapshot()
        return web.json_response(res)

    # --- Streaming Console Job Manager (SAS Firmware & Diagnostics) ---

    async def start_console_job(
        self,
        title: str,
        action: str,
        helper_args: list[str],
        needs_root: bool = True,
        allow_cancel: bool = True,
    ) -> dict[str, Any]:
        cmd, err = resolve_helper_cmd(helper_args, needs_root=needs_root)
        if err or not cmd:
            return {"ok": False, "message": err or "Helper unavailable"}

        job_id = f"job-{time.strftime('%H%M%S')}-{uuid.uuid4().hex[:6]}"
        job: dict[str, Any] = {
            "id": job_id,
            "title": title,
            "action": action,
            "cmd_display": " ".join(helper_args),
            "status": "running",
            "ok": None,
            "rc": None,
            "allow_cancel": allow_cancel,
            "started_at": time.time(),
            "finished_at": None,
            "lines": [],
        }
        self.console_jobs[job_id] = job
        self.console_job_order.insert(0, job_id)
        # Keep only the 20 most recent jobs
        for old_id in self.console_job_order[20:]:
            self.console_jobs.pop(old_id, None)
        self.console_job_order = self.console_job_order[:20]

        await self.broadcast_ws({
            "type": "console_start",
            "job": {k: v for k, v in job.items() if k != "lines"},
        })

        async def _runner() -> None:
            env = os.environ.copy()
            env["PYTHONUNBUFFERED"] = "1"
            try:
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                    env=env,
                )
                self._console_procs[job_id] = proc
                assert proc.stdout is not None
                while True:
                    raw = await proc.stdout.readline()
                    if not raw:
                        break
                    text = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                    entry = {"ts": time.strftime("%H:%M:%S"), "text": text}
                    job["lines"].append(entry)
                    if len(job["lines"]) > 5000:
                        job["lines"] = job["lines"][-4000:]
                    await self.broadcast_ws({
                        "type": "console_line",
                        "job_id": job_id,
                        "ts": entry["ts"],
                        "text": text,
                    })
                rc = await proc.wait()
            except Exception as exc:
                entry = {"ts": time.strftime("%H:%M:%S"), "text": f"[ERROR] {exc}"}
                job["lines"].append(entry)
                await self.broadcast_ws({"type": "console_line", "job_id": job_id, "ts": entry["ts"], "text": entry["text"]})
                rc = 1
            finally:
                self._console_procs.pop(job_id, None)

            if job["status"] != "cancelled":
                job["status"] = "done" if rc == 0 else "failed"
            job["rc"] = rc
            job["ok"] = (rc == 0)
            job["finished_at"] = time.time()
            if rc in (126, 127) and needs_root and os.geteuid() != 0:
                entry = {"ts": time.strftime("%H:%M:%S"), "text": "[AUTH] Polkit authorization cancelled or denied."}
                job["lines"].append(entry)
                await self.broadcast_ws({"type": "console_line", "job_id": job_id, "ts": entry["ts"], "text": entry["text"]})
            await self.broadcast_ws({
                "type": "console_done",
                "job_id": job_id,
                "status": job["status"],
                "rc": rc,
                "ok": job["ok"],
                "duration_sec": round(job["finished_at"] - job["started_at"], 2),
            })
            # Refresh snapshot after hardware/firmware commands finish
            try:
                await self.refresh_snapshot()
            except Exception:
                pass

        t = asyncio.create_task(_runner())
        self._console_tasks.add(t)
        t.add_done_callback(self._console_tasks.discard)
        return {"ok": True, "job_id": job_id, "job": {k: v for k, v in job.items() if k != "lines"}}

    async def handle_firmware_inventory(self, request: web.Request) -> web.Response:
        inv = await asyncio.to_thread(collect_firmware_inventory)
        return web.json_response({"ok": True, "firmware": inv})

    async def handle_firmware_validate_file(self, request: web.Request) -> web.Response:
        body = await request.json()
        raw_path = str(body.get("path", "")).strip()
        if not raw_path:
            return web.json_response({"ok": False, "message": "Enter a firmware file path (.bin / .rom / .fw / .lod / .fwpkg)."})
        p = Path(raw_path).expanduser()
        if not p.exists() or not p.is_file():
            return web.json_response({"ok": False, "message": f"File not found: {p}"})
        size = p.stat().st_size
        if size <= 0 or size > 64 * 1024 * 1024:
            return web.json_response({"ok": False, "message": f"Invalid firmware file size: {size} bytes (expected 1B..64MiB)."})

        def _hash() -> str:
            h = hashlib.sha256()
            with p.open("rb") as fh:
                for chunk in iter(lambda: fh.read(65536), b""):
                    h.update(chunk)
            return h.hexdigest()

        digest = await asyncio.to_thread(_hash)
        return web.json_response({
            "ok": True,
            "path": str(p.resolve()),
            "name": p.name,
            "size_bytes": size,
            "sha256": digest,
        })

    async def handle_firmware_run(self, request: web.Request) -> web.Response:
        body = await request.json()
        action = str(body.get("action", "")).strip()
        dry_run = bool(body.get("dry_run", True))

        if action == "inspect-all":
            needs_root = bool(body.get("elevate", True))
            return web.json_response(await self.start_console_job(
                title="SAS HBA, Expander & Enclosure Full Inspection",
                action=action,
                helper_args=["fw-inspect-all"],
                needs_root=needs_root,
                allow_cancel=True,
            ))

        if action == "expander-ses":
            sg_dev = str(body.get("sg_dev", "")).strip()
            return web.json_response(await self.start_console_job(
                title=f"SES Enclosure Diagnostics ({sg_dev})",
                action=action,
                helper_args=["fw-expander-ses", "--sg-dev", sg_dev],
                needs_root=True,
                allow_cancel=True,
            ))

        if action == "fwupd-check":
            args = ["fw-fwupd-check"]
            if body.get("refresh"):
                args.append("--refresh")
            return web.json_response(await self.start_console_job(
                title="LVFS Firmware Check (fwupdmgr)",
                action=action,
                helper_args=args,
                needs_root=bool(body.get("refresh", False)),
                allow_cancel=True,
            ))

        if action == "flash-hba":
            args = [
                "fw-flash-hba",
                "--controller", str(body.get("controller", "0")),
                "--tool", str(body.get("tool", "auto")),
                "--fw-file", str(body.get("fw_file", "")),
                "--mfs-etc-dir", str(self.cfg.get("mfs_etc_dir", "/etc/mfs")),
            ]
            if body.get("bios_file"):
                args.extend(["--bios-file", str(body["bios_file"])])
            if body.get("advanced"):
                args.append("--advanced")
            if body.get("force"):
                args.append("--force")
            if dry_run:
                args.append("--dry-run")
            return web.json_response(await self.start_console_job(
                title=f"{'[DRY-RUN] ' if dry_run else ''}Flash SAS HBA #{body.get('controller', '0')}",
                action=action,
                helper_args=args,
                needs_root=not dry_run,
                allow_cancel=dry_run,
            ))

        if action == "flash-expander":
            sg_dev = str(body.get("sg_dev", "")).strip()
            args = [
                "fw-flash-expander",
                "--sg-dev", sg_dev,
                "--fw-file", str(body.get("fw_file", "")),
                "--mode", str(body.get("mode", "dmc_offs")),
                "--bpw", str(body.get("bpw", 4096)),
                "--mfs-etc-dir", str(self.cfg.get("mfs_etc_dir", "/etc/mfs")),
            ]
            if body.get("activate", True):
                args.append("--activate")
            if body.get("force"):
                args.append("--force")
            if dry_run:
                args.append("--dry-run")
            return web.json_response(await self.start_console_job(
                title=f"{'[DRY-RUN] ' if dry_run else ''}Flash SAS Expander {sg_dev}",
                action=action,
                helper_args=args,
                needs_root=not dry_run,
                allow_cancel=dry_run,
            ))

        if action == "flash-drive":
            dev = str(body.get("device", "")).strip()
            args = [
                "fw-flash-drive",
                "--device", dev,
                "--fw-file", str(body.get("fw_file", "")),
                "--method", str(body.get("method", "auto")),
                "--nvme-slot", str(body.get("nvme_slot", 1)),
            ]
            if body.get("allow_online"):
                args.append("--allow-online")
            if body.get("force"):
                args.append("--force")
            if dry_run:
                args.append("--dry-run")
            return web.json_response(await self.start_console_job(
                title=f"{'[DRY-RUN] ' if dry_run else ''}Flash Drive Firmware ({dev})",
                action=action,
                helper_args=args,
                needs_root=not dry_run,
                allow_cancel=dry_run,
            ))

        if action == "sg-format":
            dev = str(body.get("device", "")).strip()
            sz = str(body.get("sector_size", 512))
            args = [
                "fw-sg-format",
                "--device", dev,
                "--sector-size", sz,
            ]
            if body.get("fmtpinfo_zero"):
                args.append("--fmtpinfo-zero")
            if dry_run:
                args.append("--dry-run")
            return web.json_response(await self.start_console_job(
                title=f"{'[DRY-RUN] ' if dry_run else ''}SAS sg_format {dev} -> {sz}B",
                action=action,
                helper_args=args,
                needs_root=not dry_run,
                allow_cancel=dry_run,
            ))

        return web.json_response({"ok": False, "message": f"Unknown firmware action: {action}"}, status=400)

    async def handle_firmware_jobs_list(self, request: web.Request) -> web.Response:
        jobs = [
            {k: v for k, v in self.console_jobs[jid].items() if k != "lines"}
            | {"line_count": len(self.console_jobs[jid]["lines"])}
            for jid in self.console_job_order
            if jid in self.console_jobs
        ]
        return web.json_response({"ok": True, "jobs": jobs})

    async def handle_firmware_job_detail(self, request: web.Request) -> web.Response:
        jid = request.match_info["job_id"]
        job = self.console_jobs.get(jid)
        if not job:
            return web.json_response({"ok": False, "message": "Job not found"}, status=404)
        return web.json_response({"ok": True, "job": job})

    async def handle_firmware_job_cancel(self, request: web.Request) -> web.Response:
        jid = request.match_info["job_id"]
        job = self.console_jobs.get(jid)
        proc = self._console_procs.get(jid)
        if not job:
            return web.json_response({"ok": False, "message": "Job not found"}, status=404)
        if not job.get("allow_cancel", True):
            return web.json_response({"ok": False, "message": "Cancelling an active firmware flash is blocked for hardware safety!"}, status=400)
        if proc and proc.returncode is None:
            job["status"] = "cancelled"
            try:
                proc.terminate()
            except Exception:
                pass
            return web.json_response({"ok": True, "message": f"Sent SIGTERM to {jid}"})
        return web.json_response({"ok": False, "message": "Job is not running"})

    async def handle_ws(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=25)
        await ws.prepare(request)
        self.ws_clients.add(ws)
        try:
            if self.latest_snapshot is None:
                await self.refresh_snapshot()
            await ws.send_str(json.dumps({"type": "snapshot", "data": self.latest_snapshot}))
            async for msg in ws:
                if msg.type == WSMsgType.TEXT and msg.data == "refresh":
                    snap = await self.refresh_snapshot()
                    await ws.send_str(json.dumps({"type": "snapshot", "data": snap}))
        finally:
            self.ws_clients.discard(ws)
        return ws

    def build_web_app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/", self.handle_index)
        app.router.add_get("/api/state", self.handle_state)
        app.router.add_get("/api/logs", self.handle_logs)
        app.router.add_get("/api/sas/catch", self.handle_sas_catch)
        app.router.add_get("/api/config", self.handle_config_get)
        app.router.add_post("/api/config", self.handle_config_post)
        app.router.add_get("/api/smart/detail", self.handle_smart_detail)
        app.router.add_post("/api/smart/scan-all", self.handle_smart_scan_all)
        app.router.add_post("/api/smart/selftest", self.handle_smart_selftest)
        app.router.add_post("/api/actions/add-drive", self.handle_add_drive)
        app.router.add_post("/api/actions/evacuate", self.handle_evacuate)
        app.router.add_post("/api/actions/retire", self.handle_retire)
        app.router.add_post("/api/actions/chunkserver", self.handle_chunkserver_ctl)
        app.router.add_post("/api/actions/chunkserver-labels", self.handle_chunkserver_labels)
        app.router.add_post("/api/actions/sclass", self.handle_sclass_manage)
        app.router.add_post("/api/actions/unmount", self.handle_unmount)
        app.router.add_post("/api/actions/mount", self.handle_mount)
        app.router.add_get("/api/firmware/inventory", self.handle_firmware_inventory)
        app.router.add_post("/api/firmware/validate-file", self.handle_firmware_validate_file)
        app.router.add_post("/api/firmware/run", self.handle_firmware_run)
        app.router.add_get("/api/firmware/jobs", self.handle_firmware_jobs_list)
        app.router.add_get("/api/firmware/jobs/{job_id}", self.handle_firmware_job_detail)
        app.router.add_post("/api/firmware/jobs/{job_id}/cancel", self.handle_firmware_job_cancel)
        app.router.add_get("/ws", self.handle_ws)
        app.router.add_static("/static", STATIC_DIR)

        async def _on_startup(_app: web.Application) -> None:
            self._poll_task = asyncio.create_task(self.broadcast_loop())

        async def _on_cleanup(_app: web.Application) -> None:
            if self._poll_task:
                self._poll_task.cancel()
                try:
                    await self._poll_task
                except asyncio.CancelledError:
                    pass
            for proc in list(self._console_procs.values()):
                if proc.returncode is None:
                    try:
                        proc.terminate()
                    except Exception:
                        pass
            for ws in list(self.ws_clients):
                await ws.close()

        app.on_startup.append(_on_startup)
        app.on_cleanup.append(_on_cleanup)
        return app


def main() -> None:
    cfg = load_config()
    ap = argparse.ArgumentParser(description=f"DriveDeck v{__version__} — Live Drive & MooseFS Dashboard")
    ap.add_argument("--host", default=cfg.get("listen_host", "127.0.0.1"))
    ap.add_argument("--port", type=int, default=int(cfg.get("listen_port", 8787)))
    ap.add_argument("--mode", choices=["auto", "moosefs", "standalone"], default=None)
    args = ap.parse_args()

    if args.mode:
        cfg["mode"] = args.mode

    dd = DriveDeckApp(cfg)
    app = dd.build_web_app()
    print(f"DriveDeck v{__version__} listening on http://{args.host}:{args.port} (mode={cfg['mode']})")
    web.run_app(app, host=args.host, port=args.port, print=None)


if __name__ == "__main__":
    main()
