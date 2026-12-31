# DriveDeck — Universal Linux Drive, SAS Firmware & MooseFS Control Center

DriveDeck is a lightweight, zero-build-step desktop GUI & wallboard monitor dashboard for Linux storage administration. It works **both** as a full **MooseFS distributed cluster control plane** and as a **standalone Linux drive health, provisioning & SAS firmware suite** (no MooseFS required).

## Key Features

- **Auto-Detecting Modes (`Auto` / `MooseFS + System` / `Standalone`):** Automatically enables MooseFS features when `mfscli` and `/etc/mfs` are present, or runs cleanly as a standalone Linux storage manager on any host.
- **Live Monitor Dashboard (Wallboard / Kiosk Ready):**
  - Real-time WebSocket streaming of drive health, temperatures, **Helium Level (`ID 22` SATA & SAS)**, SMART counters (`Reallocated / Pending / Uncorrectable / CRC / SAS Grown`), live Read/Write MB/s, capacity usage, and physical SAS expander/PHY location.
  - Dedicated **Dashboard / Kiosk Mode** (`drivedeck --kiosk` or `?kiosk=1`) for dedicated monitoring screens or LAN wallboards (`listen_host: "0.0.0.0"`).
  - Live **MooseFS Cluster Telemetry**: Total/Used/Free capacity, Chunk Health Matrix (`Missing / Endangered / Undergoal / Stable / Overgoal`), and live **Evacuation Progress & ETA** banners.
- **Dedicated Drive Management Tab:**
  - **Non-Cluster / Available Drive Discovery:** Automatically detects blank/unformatted drives, formatted non-cluster partitions, 520B NetApp/EMC sector drives, and (optionally) USB drives.
  - **Interactive Add Drive Wizard:**
    - Choose **Add to MooseFS** or **Standalone Mount**, **Format (`XFS` / `ext4` / `Btrfs`)** or **Adopt Existing Partition**.
    - **Chunkserver Topology Choices:** Provision a drive as its own **Dedicated Chunkserver** (per-drive isolation/port), **Pool Into an Existing Chunkserver** (zero-downtime append to `mfshdd*.cfg` + reload), or **Create a New Named Shared Pool** (e.g., `ssd-pool`, `nvme-pool`).
    - **Automatic SSD / NVMe Storage Class Provisioning:** Auto-detects NVMe and SATA/SAS SSDs, suggests chunkserver `LABELS` (`N` / `S`), and creates/ensures a dedicated strict MooseFS storage class via `mfsscadmin` — plus a built-in **Storage Classes & Chunkserver Label Manager** in Drive Management.
    - Includes **Dry-Run Preview**, automatic **SMART & Helium pre-flight checks**, and automatic `/etc/fstab` backups.
  - **Pool-Safe Evacuate & Retire Controls:** Mark `*` on ONLY the selected drive's mount line, reload sibling drives with zero downtime when retiring from a shared pool (or stop & archive configs to `/etc/mfs/retired/` when dedicated), or unmount standalone drives.
- **SAS Topology & 5-Second Live PHY Error Catcher:** Visualizes HBA → Expander → 4-lane PHY Group → Drive bays and samples live `+invalid_dword` / `+sync_loss` deltas to pinpoint flaky cables or backplane slots.
- **SAS Firmware & Diagnostics Tools (with Live Streaming Console):**
  - **Live Hardware Inventory:** Automatically reads SAS/RAID HBA firmware/BIOS/MPI/NVData versions (`/sys/class/scsi_host`), SAS Expanders & SES Enclosures (`/sys/class/sas_expander`, `/sys/class/enclosure`, `/dev/sg*`), and drive firmware revisions + sector sizes.
  - **Live Streaming Console Terminal:** Streams unbuffered real-time stdout/stderr over WebSocket with job history, timestamps, color-highlighted status lines, Copy/Save `.log`, and safe job cancellation.
  - **Integrated Tools:**
    - Full HBA/Expander/SES Diagnostics (`lsscsi -g`, `sg_inq`, `sg_ses --status`, `sas2flash`/`sas3flash`/`storcli`, `fwupdmgr`)
    - **SAS HBA Firmware Flasher** (`sas2flash`, `sas3flash`, `storcli` / `perccli`) with SHA-256 verification, dry-run command preview, active-evacuation safety block, and typed confirmation
    - **SAS Expander / SES Enclosure Flasher** (`sg_write_buffer` Modes 5 / 7 / 0xE + `activate_mc`), strictly verifying target `/dev/sg*` is SCSI Type 13 (Enclosure Services)
    - **Drive Firmware Updater** (`sg_write_buffer` for SAS, `hdparm --fwdownload-mode7` for SATA, `nvme fw-download`/`fw-commit` for NVMe, `openSeaChest_Firmware`)
    - **Enterprise 520B/528B → 512B/4096B SAS Reformat** (`sg_format --format --size=512 --fmtpinfo=0`) with live streaming progress and OS/mounted-disk refusal
- **Safe Privilege Model:** Read-only monitoring runs unprivileged; privileged admin & firmware actions elevate cleanly via native Polkit (`pkexec`) using the bundled `org.drivedeck.helper.policy`.

---

## Installation (Multi-Distro Releases)

Pre-built packages for Arch, Debian/Ubuntu, Fedora/RHEL/openSUSE, and universal Linux are published automatically on the [GitHub Releases](https://github.com/rinkydinkyproject/drivedeck/releases) page.

### Arch Linux / CachyOS / Manjaro / EndeavourOS
```bash
sudo pacman -U drivedeck-*.pkg.tar.zst
```
Or build locally from this repo:
```bash
bash packaging/arch/build-arch.sh
sudo pacman -U dist/drivedeck-*.pkg.tar.zst
```

### Debian / Ubuntu / Linux Mint / Pop!_OS
```bash
sudo apt install ./drivedeck_*_all.deb
```

### Fedora / RHEL / Rocky / Alma / openSUSE
```bash
sudo dnf install ./drivedeck-*.noarch.rpm
# openSUSE:
sudo zypper install ./drivedeck-*.noarch.rpm
```

### Universal Portable Tarball / Source Install (Any Distro)
```bash
tar -xzf drivedeck-*-linux-any.tar.gz
cd drivedeck-*
./install.sh
```

---

## Usage

```bash
# Open desktop GUI application window:
drivedeck

# Open fullscreen on a dedicated monitor dashboard (Esc to exit):
drivedeck --kiosk

# Force standalone mode (no MooseFS):
drivedeck --mode standalone

# Run server bound to LAN so other monitors/tablets can view http://<host>:8787:
drivedeck --server-only --host 0.0.0.0 --port 8787

# Enable persistent background user daemon:
systemctl --user enable --now drivedeck.service
```

## Building Packages Locally

```bash
# Builds portable tarball plus any native packages (.pkg.tar.zst, .deb, .rpm) supported by installed tools:
bash packaging/build-all.sh
```

## License

MIT — see [LICENSE](LICENSE).
