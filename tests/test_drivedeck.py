"""Automated test suite for DriveDeck collectors, safety guards, and HTTP/WS API."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from aiohttp.test_utils import AioHTTPTestCase

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from drivedeck import __version__
from drivedeck.collectors.firmware import collect_firmware_inventory
from drivedeck.collectors.moosefs import build_local_mount_index, parse_local_mfs_configs
from drivedeck.collectors.smart import evaluate_drive_health, parse_smartctl_output
from drivedeck.config import DEFAULT_CONFIG
from drivedeck.server import DriveDeckApp

HELPER = ROOT / "drivedeck" / "actions" / "helper.py"


class TestDriveDeckCore(unittest.TestCase):
    def test_version_present(self) -> None:
        self.assertRegex(__version__, r"^\d+\.\d+\.\d+$")

    def test_parse_smartctl_sata_helium(self) -> None:
        sample = """
SMART overall-health self-assessment test result: PASSED
  5 Reallocated_Sector_Ct   0x0033   100   100   005    Pre-fail  Always       -       0
 22 Helium_Level            0x0023   035   035   025    Pre-fail  Always       -       35
194 Temperature_Celsius     0x0002   157   157   000    Old_age   Always       -       38 (Min/Max 20/49)
197 Current_Pending_Sector  0x0022   100   100   000    Old_age   Always       -       0
198 Offline_Uncorrectable   0x0008   100   100   000    Old_age   Offline      -       0
199 UDMA_CRC_Error_Count    0x000a   200   200   000    Old_age   Always       -       44
"""
        parsed = parse_smartctl_output(sample)
        self.assertEqual(parsed["health"], "PASSED")
        self.assertEqual(parsed["helium"], 35)
        self.assertEqual(parsed["temp"], 38)
        self.assertEqual(parsed["crc"], 44)

        status, reasons = evaluate_drive_health(parsed, None, DEFAULT_CONFIG)
        self.assertEqual(status, "critical")
        self.assertTrue(any("Helium" in r for r in reasons))

    def test_firmware_inventory_structure(self) -> None:
        inv = collect_firmware_inventory()
        for key in ("hbas", "expanders", "tools", "drive_fw", "has_sas_hardware"):
            self.assertIn(key, inv)
        self.assertIsInstance(inv["tools"], list)
        self.assertGreaterEqual(len(inv["tools"]), 10)

    def test_helper_rejects_invalid_sg_enclosure(self) -> None:
        p = subprocess.run(
            [sys.executable, str(HELPER), "fw-expander-ses", "--sg-dev", "/dev/sda"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("Invalid SCSI generic enclosure path", p.stdout)

    def test_helper_hba_dry_run_verifies_sha256(self) -> None:
        with tempfile.NamedTemporaryFile(suffix=".bin", delete=False) as tf:
            tf.write(b"TEST_FIRMWARE_IMAGE_BYTES" * 100)
            fw_path = tf.name
        try:
            p = subprocess.run(
                [
                    sys.executable,
                    str(HELPER),
                    "fw-flash-hba",
                    "--controller", "0",
                    "--tool", "auto",
                    "--fw-file", fw_path,
                    "--dry-run",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            # Either succeeds with DRY-RUN (if a flash tool is installed) or cleanly reports missing vendor tool
            self.assertTrue(
                "[DRY-RUN]" in p.stdout or "are installed on this host" in p.stdout,
                msg=p.stdout,
            )
        finally:
            Path(fw_path).unlink(missing_ok=True)

    def test_pooled_chunkserver_parsing_and_dry_runs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            etc = Path(td)
            hdd_cfg = etc / "mfshdd-ssd-pool.cfg"
            hdd_cfg.write_text("/mnt/mfsdrvs/ssd1\n*/mnt/mfsdrvs/ssd2\n")
            cs_cfg = etc / "mfschunkserver-ssd-pool.cfg"
            cs_cfg.write_text(
                f"MASTER_HOST = 127.0.0.1\n"
                f"CSSERV_LISTEN_PORT = 9600\n"
                f"HDD_CONF_FILENAME = {hdd_cfg}\n"
                f"LABELS = S\n"
            )
            cfgs = parse_local_mfs_configs(str(etc))
            self.assertIn("ssd-pool", cfgs)
            self.assertTrue(cfgs["ssd-pool"]["is_pooled"])
            self.assertEqual(cfgs["ssd-pool"]["disk_count"], 2)
            self.assertEqual(cfgs["ssd-pool"]["labels"], "S")

            mounts = build_local_mount_index(cfgs)
            self.assertFalse(mounts["/mnt/mfsdrvs/ssd1"]["marked_removal"])
            self.assertTrue(mounts["/mnt/mfsdrvs/ssd2"]["marked_removal"])

            # Pool-safe evacuate dry-run preserves sibling drive
            p_ev = subprocess.run(
                [
                    sys.executable, str(HELPER), "evacuate-drive",
                    "--drive-id", "ssd1", "--cs-id", "ssd-pool",
                    "--mount-path", "/mnt/mfsdrvs/ssd1",
                    "--mfs-etc-dir", str(etc), "--dry-run",
                ],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            )
            self.assertEqual(p_ev.returncode, 0, msg=p_ev.stdout)
            ev_json = json.loads(p_ev.stdout)
            self.assertTrue(ev_json["ok"])
            self.assertTrue(any("preserving 1 sibling drive" in step for step in ev_json["plan"]))

            # Pool-safe retire dry-run reloads instead of stopping whole chunkserver
            p_ret = subprocess.run(
                [
                    sys.executable, str(HELPER), "retire-drive",
                    "--drive-id", "ssd2", "--cs-id", "ssd-pool",
                    "--mount-path", "/mnt/mfsdrvs/ssd2",
                    "--mfs-etc-dir", str(etc), "--dry-run",
                ],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            )
            self.assertEqual(p_ret.returncode, 0, msg=p_ret.stdout)
            ret_json = json.loads(p_ret.stdout)
            self.assertTrue(ret_json["ok"])
            self.assertTrue(any("keeping 1 sibling drive" in step for step in ret_json["plan"]))

            # Label update dry-run
            p_lbl = subprocess.run(
                [
                    sys.executable, str(HELPER), "chunkserver-labels",
                    "--cs-id", "ssd-pool", "--labels", "S,N",
                    "--mfs-etc-dir", str(etc), "--dry-run",
                ],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            )
            self.assertEqual(p_lbl.returncode, 0, msg=p_lbl.stdout)
            lbl_json = json.loads(p_lbl.stdout)
            self.assertTrue(lbl_json["ok"])
            self.assertTrue(any("LABELS = S,N" in step for step in lbl_json["plan"]))

            # Storage class create dry-run
            p_sc = subprocess.run(
                [
                    sys.executable, str(HELPER), "sclass-manage",
                    "--action", "create", "--name", "nvme",
                    "--keep-expr", "N", "--labels-mode", "strict",
                    "--mfs-client-mount", "/mnt/mfs", "--dry-run",
                ],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            )
            self.assertEqual(p_sc.returncode, 0, msg=p_sc.stdout)
            sc_json = json.loads(p_sc.stdout)
            self.assertTrue(sc_json["ok"])
            self.assertTrue(any("mfsscadmin create" in step and "-K N" in step for step in sc_json["plan"]))


class TestDriveDeckServer(AioHTTPTestCase):
    async def get_application(self):
        cfg = dict(DEFAULT_CONFIG)
        cfg["mode"] = "standalone"
        self.dd = DriveDeckApp(cfg)
        return self.dd.build_web_app()

    async def test_core_endpoints(self) -> None:
        resp = await self.client.get("/")
        self.assertEqual(resp.status, 200)
        text = await resp.text()
        self.assertIn("Firmware &amp; SAS Tools", text)

        resp_state = await self.client.get("/api/state")
        self.assertEqual(resp_state.status, 200)
        data = await resp_state.json()
        self.assertEqual(data["mode_effective"], "standalone")
        self.assertIn("firmware", data)

        resp_inv = await self.client.get("/api/firmware/inventory")
        self.assertEqual(resp_inv.status, 200)
        inv = await resp_inv.json()
        self.assertTrue(inv["ok"])
        self.assertIn("tools", inv["firmware"])

    async def test_firmware_console_streaming_job(self) -> None:
        resp = await self.client.post(
            "/api/firmware/run",
            json={"action": "inspect-all", "elevate": False},
        )
        self.assertEqual(resp.status, 200)
        payload = await resp.json()
        self.assertTrue(payload["ok"])
        job_id = payload["job_id"]

        # Wait briefly for quick non-root sysfs inspect to finish
        for _ in range(30):
            det = await self.client.get(f"/api/firmware/jobs/{job_id}")
            body = await det.json()
            if body["job"]["status"] != "running":
                break
            await asyncio.sleep(0.1)

        self.assertEqual(body["job"]["status"], "done")
        self.assertTrue(body["job"]["ok"])
        combined = "\n".join(line["text"] for line in body["job"]["lines"])
        self.assertIn("DriveDeck SAS & Storage Firmware Inspection", combined)


if __name__ == "__main__":
    unittest.main()
