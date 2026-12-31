"""SAS HBA, SAS Expander/SES Enclosure, Drive Firmware & Firmware Tooling Collector."""

from __future__ import annotations

import glob
import os
import re
import shutil
from pathlib import Path
from typing import Any

from .system import run_cmd

HBA_DRIVERS = {
    "mpt2sas",
    "mpt3sas",
    "megaraid_sas",
    "smartpqi",
    "hpsa",
    "aacraid",
    "pm80xx",
    "mvsas",
    "isci",
    "qla2xxx",
    "lpfc",
    "3w-sas",
}

FIRMWARE_TOOLS_META: list[dict[str, str]] = [
    {
        "id": "sg_inq",
        "bin": "sg_inq",
        "category": "SAS / SCSI",
        "role": "SCSI/SAS Inquiry & VPD firmware inspection",
        "pkg_arch": "sudo pacman -S sg3_utils",
        "pkg_deb": "sudo apt install sg3-utils",
        "pkg_rpm": "sudo dnf install sg3_utils",
    },
    {
        "id": "sg_ses",
        "bin": "sg_ses",
        "category": "SAS Expander",
        "role": "SAS Expander / SES Enclosure sensors & slot status",
        "pkg_arch": "sudo pacman -S sg3_utils",
        "pkg_deb": "sudo apt install sg3-utils",
        "pkg_rpm": "sudo dnf install sg3_utils",
    },
    {
        "id": "sg_write_buffer",
        "bin": "sg_write_buffer",
        "category": "SAS Flash",
        "role": "Flash SAS Expanders & SAS Drive firmware (SCSI Write Buffer)",
        "pkg_arch": "sudo pacman -S sg3_utils",
        "pkg_deb": "sudo apt install sg3-utils",
        "pkg_rpm": "sudo dnf install sg3_utils",
    },
    {
        "id": "sg_format",
        "bin": "sg_format",
        "category": "SAS Reformat",
        "role": "Reformat enterprise 520B/528B SAS drives to 512B/4096B",
        "pkg_arch": "sudo pacman -S sg3_utils",
        "pkg_deb": "sudo apt install sg3-utils",
        "pkg_rpm": "sudo dnf install sg3_utils",
    },
    {
        "id": "sas2flash",
        "bin": "sas2flash",
        "category": "SAS2 HBA",
        "role": "Broadcom/LSI SAS2008 / SAS2116 / SAS2308 IT/IR HBA Flasher",
        "pkg_arch": "yay -S sas2flash (or Broadcom Installer_P20_for_Linux)",
        "pkg_deb": "Broadcom Installer_P20_for_Linux (copy sas2flash to /usr/local/sbin/)",
        "pkg_rpm": "Broadcom Installer_P20_for_Linux (copy sas2flash to /usr/local/sbin/)",
    },
    {
        "id": "sas3flash",
        "bin": "sas3flash",
        "category": "SAS3 HBA",
        "role": "Broadcom/LSI SAS3008 / SAS34xx HBA Flasher",
        "pkg_arch": "yay -S sas3flash (or Broadcom SAS3Flash_linux)",
        "pkg_deb": "Broadcom SAS3Flash_linux (copy sas3flash to /usr/local/sbin/)",
        "pkg_rpm": "Broadcom SAS3Flash_linux (copy sas3flash to /usr/local/sbin/)",
    },
    {
        "id": "storcli",
        "bin": "storcli",
        "alt_bins": "storcli64,perccli,perccli64",
        "category": "MegaRAID / SAS3+",
        "role": "Broadcom StorCLI / Dell PERCCLI (HBA355/9400/9500/MegaRAID)",
        "pkg_arch": "yay -S storcli",
        "pkg_deb": "Broadcom StorCLI .deb package",
        "pkg_rpm": "Broadcom StorCLI .rpm package",
    },
    {
        "id": "fwupdmgr",
        "bin": "fwupdmgr",
        "category": "LVFS",
        "role": "Linux Vendor Firmware Service (NVMe, SATA, BIOS, USB, PCIe)",
        "pkg_arch": "sudo pacman -S fwupd",
        "pkg_deb": "sudo apt install fwupd",
        "pkg_rpm": "sudo dnf install fwupd",
    },
    {
        "id": "hdparm",
        "bin": "hdparm",
        "category": "SATA Drive",
        "role": "SATA drive firmware download (--fwdownload / mode7)",
        "pkg_arch": "sudo pacman -S hdparm",
        "pkg_deb": "sudo apt install hdparm",
        "pkg_rpm": "sudo dnf install hdparm",
    },
    {
        "id": "nvme",
        "bin": "nvme",
        "category": "NVMe Drive",
        "role": "NVMe firmware download & commit (nvme-cli)",
        "pkg_arch": "sudo pacman -S nvme-cli",
        "pkg_deb": "sudo apt install nvme-cli",
        "pkg_rpm": "sudo dnf install nvme-cli",
    },
    {
        "id": "openSeaChest_Firmware",
        "bin": "openSeaChest_Firmware",
        "category": "Enterprise Drive",
        "role": "Seagate openSeaChest SATA/SAS/NVMe Firmware Utility",
        "pkg_arch": "yay -S openseachest-git",
        "pkg_deb": "https://github.com/Seagate/openSeaChest/releases",
        "pkg_rpm": "https://github.com/Seagate/openSeaChest/releases",
    },
    {
        "id": "lsscsi",
        "bin": "lsscsi",
        "category": "SCSI Map",
        "role": "List SCSI/SAS hosts, enclosures, and /dev/sg* mappings",
        "pkg_arch": "sudo pacman -S lsscsi",
        "pkg_deb": "sudo apt install lsscsi",
        "pkg_rpm": "sudo dnf install lsscsi",
    },
]


def _read_attr(path: str | Path) -> str:
    try:
        raw = Path(path).read_bytes()
        raw = raw.split(b"\x00", 1)[0]
        return raw.decode("utf-8", errors="ignore").strip()
    except Exception:
        return ""


def _read_pci_desc(bdf: str) -> str:
    if not bdf or not shutil.which("lspci"):
        return ""
    rc, out = run_cmd(["lspci", "-s", bdf], timeout=4)
    if rc == 0 and out.strip():
        line = out.strip().splitlines()[0]
        return line.split(" ", 1)[1].strip() if " " in line else line
    return ""


def _recommend_hba_tool(driver: str, product: str, board: str) -> str:
    drv = driver.lower()
    prod = f"{product} {board}".upper()
    if drv == "mpt2sas" or "SAS2" in prod or "920" in prod or "921" in prod:
        return "sas2flash"
    if drv == "mpt3sas":
        if any(tok in prod for tok in ("SAS34", "SAS35", "SAS36", "SAS38", "9400", "9500", "9600")):
            return "storcli"
        return "sas3flash"
    if drv == "megaraid_sas":
        return "storcli"
    if drv in ("smartpqi", "hpsa"):
        return "fwupdmgr / ssacli"
    return "fwupdmgr"


def collect_firmware_tools() -> list[dict[str, Any]]:
    """Detect installed vs missing SAS/storage firmware utilities."""
    extra_dirs = ["/usr/local/sbin", "/usr/sbin", "/sbin", "/opt/MegaRAID/storcli", "/opt/MegaRAID/perccli"]
    env_path = os.environ.get("PATH", "")
    search_path = os.pathsep.join([env_path, *extra_dirs])

    tools: list[dict[str, Any]] = []
    for meta in FIRMWARE_TOOLS_META:
        candidates = [meta["bin"]]
        if meta.get("alt_bins"):
            candidates.extend(b.strip() for b in meta["alt_bins"].split(",") if b.strip())
        found_path = None
        found_bin = meta["bin"]
        for c in candidates:
            p = shutil.which(c, path=search_path)
            if p:
                found_path = p
                found_bin = c
                break
        tools.append({
            **meta,
            "installed": found_path is not None,
            "resolved_bin": found_bin if found_path else None,
            "path": found_path,
        })
    return tools


def _block_sysfs_paths() -> list[str]:
    """Return resolved /sys/devices paths for all sd* disks (fast, never follows sysfs cycles)."""
    return [os.path.realpath(b) for b in glob.glob("/sys/block/sd*")]


def collect_hbas() -> list[dict[str, Any]]:
    """Collect SAS/RAID HBA controllers and their firmware/BIOS/MPI versions from sysfs."""
    hbas: list[dict[str, Any]] = []
    block_paths = _block_sysfs_paths()
    for hdir in sorted(glob.glob("/sys/class/scsi_host/host*")):
        host = os.path.basename(hdir)
        proc = _read_attr(f"{hdir}/proc_name")
        fw = _read_attr(f"{hdir}/version_fw")
        bios = _read_attr(f"{hdir}/version_bios")
        prod = _read_attr(f"{hdir}/version_product")
        board = _read_attr(f"{hdir}/board_name")
        if proc.lower() not in HBA_DRIVERS and not (fw or bios or prod or board):
            continue

        real = os.path.realpath(hdir)
        pci_matches = re.findall(r"([0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-9a-fA-F])", real)
        bdf = pci_matches[-1] if pci_matches else ""
        pci_desc = _read_pci_desc(bdf)

        # Count attached disks under this host without recursive sysfs traversal
        attached_disks = sum(1 for rp in block_paths if f"/{host}/" in rp)

        hbas.append({
            "host": host,
            "controller_index": len(hbas),
            "driver": proc or "unknown",
            "product": prod,
            "board_name": board,
            "board_assembly": _read_attr(f"{hdir}/board_assembly"),
            "board_tracer": _read_attr(f"{hdir}/board_tracer"),
            "version_fw": fw,
            "version_bios": bios,
            "version_mpi": _read_attr(f"{hdir}/version_mpi"),
            "version_nvdata": _read_attr(f"{hdir}/version_nvdata_persistent") or _read_attr(f"{hdir}/version_nvdata_default"),
            "sas_address": _read_attr(f"{hdir}/host_sas_address"),
            "active_mode": _read_attr(f"{hdir}/active_mode"),
            "ioc_reset_count": _read_attr(f"{hdir}/ioc_reset_count"),
            "state": _read_attr(f"{hdir}/state") or "running",
            "pci_bdf": bdf,
            "pci_desc": pci_desc,
            "attached_disks": attached_disks,
            "recommended_tool": _recommend_hba_tool(proc, prod, board),
        })
    return hbas


def collect_sas_expanders_firmware() -> list[dict[str, Any]]:
    """Collect SAS expanders and correlate with SES /sys/class/enclosure + /dev/sg* nodes."""
    # Step 1: Map enclosure sysfs paths -> sg device & SCSI address
    enclosures_by_expander: dict[str, dict[str, Any]] = {}
    standalone_enclosures: list[dict[str, Any]] = []

    for enc_link in sorted(glob.glob("/sys/class/enclosure/*")):
        enc_id = os.path.basename(enc_link)
        real = os.path.realpath(enc_link)
        vendor = _read_attr(f"{enc_link}/device/vendor")
        model = _read_attr(f"{enc_link}/device/model")
        rev = _read_attr(f"{enc_link}/device/rev")
        sg_nodes = [os.path.basename(p) for p in glob.glob(f"{enc_link}/device/scsi_generic/sg*")]
        sg_dev = f"/dev/{sg_nodes[0]}" if sg_nodes else ""

        m_exp = re.search(r"(expander-\d+:\d+)", real)
        info = {
            "enclosure_id": enc_id,
            "sg_dev": sg_dev,
            "vendor": vendor,
            "model": model,
            "rev": rev,
            "sysfs_path": real,
        }
        if m_exp:
            enclosures_by_expander[m_exp.group(1)] = info
        else:
            standalone_enclosures.append(info)

    # Also catch any type-13 (SES enclosure) sg devices that aren't in /sys/class/enclosure
    seen_sgs = {e["sg_dev"] for e in enclosures_by_expander.values() if e["sg_dev"]}
    seen_sgs.update(e["sg_dev"] for e in standalone_enclosures if e["sg_dev"])
    for sg_dir in sorted(glob.glob("/sys/class/scsi_generic/sg*")):
        if _read_attr(f"{sg_dir}/device/type") != "13":
            continue
        sg_dev = f"/dev/{os.path.basename(sg_dir)}"
        if sg_dev in seen_sgs:
            continue
        real = os.path.realpath(sg_dir)
        m_exp = re.search(r"(expander-\d+:\d+)", real)
        info = {
            "enclosure_id": os.path.basename(os.path.dirname(os.path.realpath(f"{sg_dir}/device"))),
            "sg_dev": sg_dev,
            "vendor": _read_attr(f"{sg_dir}/device/vendor"),
            "model": _read_attr(f"{sg_dir}/device/model"),
            "rev": _read_attr(f"{sg_dir}/device/rev"),
            "sysfs_path": real,
        }
        if m_exp and m_exp.group(1) not in enclosures_by_expander:
            enclosures_by_expander[m_exp.group(1)] = info
        else:
            standalone_enclosures.append(info)

    # Step 2: Walk /sys/class/sas_expander/expander-* (same source as hp_expander_firmware_check.sh)
    results: list[dict[str, Any]] = []
    block_paths = _block_sysfs_paths()
    for edir in sorted(glob.glob("/sys/class/sas_expander/expander-*")):
        name = os.path.basename(edir)
        real = os.path.realpath(edir)
        m_host = re.search(r"(host\d+)", real)
        enc = enclosures_by_expander.get(name, {})

        vendor = _read_attr(f"{edir}/vendor_id") or enc.get("vendor", "")
        product = _read_attr(f"{edir}/product_id") or enc.get("model", "")
        rev = _read_attr(f"{edir}/product_rev") or enc.get("rev", "")
        comp_vendor = _read_attr(f"{edir}/component_vendor_id")
        comp_id = _read_attr(f"{edir}/component_id")
        comp_rev = _read_attr(f"{edir}/component_revision_id")
        sas_addr = _read_attr(f"/sys/class/sas_device/{name}/sas_address")
        level = _read_attr(f"{edir}/level")

        # Count attached block devices beneath this expander without recursive sysfs walk
        attached_disks = sum(1 for rp in block_paths if f"/{name}/" in rp)

        results.append({
            "name": name,
            "host": m_host.group(1) if m_host else "",
            "vendor": vendor,
            "product": product,
            "firmware_rev": rev,
            "component_vendor": comp_vendor,
            "component_id": comp_id,
            "component_rev": comp_rev,
            "sas_address": sas_addr,
            "level": level,
            "enclosure_id": enc.get("enclosure_id", ""),
            "sg_dev": enc.get("sg_dev", ""),
            "attached_disks": attached_disks,
            "flash_method": "sg_write_buffer" if enc.get("sg_dev") else "vendor_utility",
        })

    # Include any standalone SES enclosures not backed by sas_expander
    for enc in standalone_enclosures:
        results.append({
            "name": f"enclosure-{enc['enclosure_id']}",
            "host": "",
            "vendor": enc["vendor"],
            "product": enc["model"],
            "firmware_rev": enc["rev"],
            "component_vendor": "",
            "component_id": "",
            "component_rev": "",
            "sas_address": "",
            "level": "",
            "enclosure_id": enc["enclosure_id"],
            "sg_dev": enc["sg_dev"],
            "attached_disks": 0,
            "flash_method": "sg_write_buffer" if enc.get("sg_dev") else "vendor_utility",
        })

    return results


def collect_drive_firmware_map() -> dict[str, dict[str, str]]:
    """Map block device name (e.g. 'sda', 'nvme0n1') -> firmware rev and /dev/sgX node."""
    out: dict[str, dict[str, str]] = {}
    for bdir in sorted(glob.glob("/sys/block/*")):
        dev = os.path.basename(bdir)
        if dev.startswith(("loop", "ram", "zram", "dm-", "sr", "fd")):
            continue
        rev = _read_attr(f"{bdir}/device/rev") or _read_attr(f"{bdir}/device/firmware_rev")
        if not rev and dev.startswith("nvme"):
            ctrl = re.sub(r"n\d+$", "", dev)
            rev = _read_attr(f"/sys/class/nvme/{ctrl}/firmware_rev")
        sg_nodes = [os.path.basename(p) for p in glob.glob(f"{bdir}/device/scsi_generic/sg*")]
        out[dev] = {
            "firmware_rev": rev,
            "sg_dev": f"/dev/{sg_nodes[0]}" if sg_nodes else "",
        }
    return out


def collect_firmware_inventory() -> dict[str, Any]:
    """Assemble complete SAS HBA, Expander, Tooling, and Drive Firmware inventory."""
    hbas = collect_hbas()
    expanders = collect_sas_expanders_firmware()
    tools = collect_firmware_tools()
    drive_fw = collect_drive_firmware_map()
    return {
        "hbas": hbas,
        "expanders": expanders,
        "tools": tools,
        "drive_fw": drive_fw,
        "has_sas_hardware": bool(hbas or expanders),
    }
