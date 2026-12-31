Name:           drivedeck
Version:        1.2.0
Release:        1%{?dist}
Summary:        Universal Linux Drive Health, SAS Firmware & MooseFS Control Center
License:        MIT
URL:            https://github.com/rinkydinkyproject/drivedeck
Source0:        %{name}-%{version}.tar.gz
BuildArch:      noarch

Requires:       python3 >= 3.10
Requires:       python3-aiohttp
Requires:       python3-psutil
Requires:       smartmontools
Requires:       parted
Requires:       util-linux
Requires:       sg3_utils
Requires:       polkit
Requires:       curl
Recommends:     lsscsi
Recommends:     hdparm
Recommends:     nvme-cli
Recommends:     fwupd
Recommends:     xfsprogs
Recommends:     e2fsprogs

%description
DriveDeck is a lightweight GUI and wallboard monitor dashboard for Linux
storage management. It provides real-time WebSocket drive telemetry, SMART and
Helium (ID 22) leak monitoring, non-cluster drive discovery & provisioning,
SAS HBA/Expander topology and firmware flashing tools with a live streaming
console view, and full optional MooseFS cluster control.

%prep
%setup -q

%build
# Pure Python + vanilla web frontend; no compilation step required.

%install
install -dm755 %{buildroot}/usr/lib/drivedeck
cp -a drivedeck %{buildroot}/usr/lib/drivedeck/
find %{buildroot}/usr/lib/drivedeck -type d -name '__pycache__' -exec rm -rf {} +

install -Dm755 packaging/drivedeck-helper %{buildroot}/usr/lib/drivedeck/drivedeck-helper
chmod 755 %{buildroot}/usr/lib/drivedeck/drivedeck/actions/helper.py
install -Dm755 drivedeck-launch %{buildroot}/usr/bin/drivedeck

install -Dm644 packaging/polkit/org.drivedeck.helper.policy \
  %{buildroot}/usr/share/polkit-1/actions/org.drivedeck.helper.policy
install -Dm644 packaging/drivedeck.desktop \
  %{buildroot}/usr/share/applications/drivedeck.desktop
install -Dm644 packaging/drivedeck.svg \
  %{buildroot}/usr/share/icons/hicolor/scalable/apps/drivedeck.svg
install -Dm644 packaging/systemd/drivedeck.service \
  %{buildroot}/usr/lib/systemd/user/drivedeck.service

%files
%license LICENSE
%doc README.md
/usr/bin/drivedeck
/usr/lib/drivedeck/
/usr/share/polkit-1/actions/org.drivedeck.helper.policy
/usr/share/applications/drivedeck.desktop
/usr/share/icons/hicolor/scalable/apps/drivedeck.svg
/usr/lib/systemd/user/drivedeck.service

%changelog
* Thu Dec 31 2026 rinkydinkyproject <https://github.com/rinkydinkyproject/drivedeck> - 1.2.0-1
- Added MooseFS chunkserver pooling (dedicated, pool into existing, or create named pool)
- Added automatic SSD/NVMe detection with MooseFS chunkserver LABELS & storage class (mfsscadmin) provisioning
- Made evacuate & retire pool-safe (reloads sibling drives without downtime)

* Thu Dec 31 2026 rinkydinkyproject <https://github.com/rinkydinkyproject/drivedeck> - 1.1.0-1
- Added SAS Firmware & Diagnostics Tools tab with live streaming console view
- Added multi-distro packaging (Arch, Debian/Ubuntu, Fedora/RHEL, portable tarball) and Polkit policy
