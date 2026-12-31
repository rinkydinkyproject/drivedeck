#!/usr/bin/env bash
# Build a Debian / Ubuntu / Mint / Pop!_OS .deb package using dpkg-deb.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
VERSION="${1:-$(python3 -c "import sys; sys.path.insert(0, '${ROOT_DIR}'); import drivedeck; print(drivedeck.__version__)")}"
OUT_DIR="${ROOT_DIR}/dist"
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT

PKG_ROOT="${STAGE}/drivedeck_${VERSION}_all"
mkdir -p "$OUT_DIR" \
  "${PKG_ROOT}/DEBIAN" \
  "${PKG_ROOT}/usr/lib/drivedeck" \
  "${PKG_ROOT}/usr/bin" \
  "${PKG_ROOT}/usr/share/polkit-1/actions" \
  "${PKG_ROOT}/usr/share/applications" \
  "${PKG_ROOT}/usr/share/icons/hicolor/scalable/apps" \
  "${PKG_ROOT}/usr/lib/systemd/user" \
  "${PKG_ROOT}/usr/share/doc/drivedeck"

cp -a "${ROOT_DIR}/drivedeck" "${PKG_ROOT}/usr/lib/drivedeck/"
find "${PKG_ROOT}/usr/lib/drivedeck" -type d -name '__pycache__' -exec rm -rf {} +

install -m755 "${ROOT_DIR}/packaging/drivedeck-helper" "${PKG_ROOT}/usr/lib/drivedeck/drivedeck-helper"
chmod 755 "${PKG_ROOT}/usr/lib/drivedeck/drivedeck/actions/helper.py"
install -m755 "${ROOT_DIR}/drivedeck-launch" "${PKG_ROOT}/usr/bin/drivedeck"
install -m644 "${ROOT_DIR}/packaging/polkit/org.drivedeck.helper.policy" "${PKG_ROOT}/usr/share/polkit-1/actions/org.drivedeck.helper.policy"
install -m644 "${ROOT_DIR}/packaging/drivedeck.desktop" "${PKG_ROOT}/usr/share/applications/drivedeck.desktop"
install -m644 "${ROOT_DIR}/packaging/drivedeck.svg" "${PKG_ROOT}/usr/share/icons/hicolor/scalable/apps/drivedeck.svg"
install -m644 "${ROOT_DIR}/packaging/systemd/drivedeck.service" "${PKG_ROOT}/usr/lib/systemd/user/drivedeck.service"
install -m644 "${ROOT_DIR}/LICENSE" "${PKG_ROOT}/usr/share/doc/drivedeck/copyright"
install -m644 "${ROOT_DIR}/README.md" "${PKG_ROOT}/usr/share/doc/drivedeck/README.md"

INSTALLED_KB="$(du -sk "${PKG_ROOT}/usr" | awk '{print $1}')"

cat <<EOF > "${PKG_ROOT}/DEBIAN/control"
Package: drivedeck
Version: ${VERSION}
Section: admin
Priority: optional
Architecture: all
Installed-Size: ${INSTALLED_KB}
Maintainer: rinkydinkyproject <https://github.com/rinkydinkyproject/drivedeck>
Homepage: https://github.com/rinkydinkyproject/drivedeck
Depends: python3 (>= 3.10), python3-aiohttp, python3-psutil, smartmontools, parted, util-linux, sg3-utils, curl, polkitd | policykit-1
Recommends: lsscsi, hdparm, nvme-cli, fwupd, xfsprogs, e2fsprogs
Suggests: moosefs-cli, moosefs-chunkserver, btrfs-progs, chromium | chromium-browser
Description: Universal Linux Drive Health, SAS Firmware & MooseFS Control Center
 DriveDeck is a lightweight GUI and wallboard monitor dashboard for Linux
 storage management. It provides real-time WebSocket drive telemetry,
 SMART and Helium (ID 22) leak monitoring, non-cluster drive discovery and
 provisioning, SAS HBA/Expander topology and live firmware tools with a
 streaming console view, and optional MooseFS cluster management.
EOF

cat <<'EOF' > "${PKG_ROOT}/DEBIAN/postinst"
#!/bin/sh
set -e
if command -v update-desktop-database >/dev/null 2>&1; then
  update-desktop-database -q /usr/share/applications || true
fi
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
  gtk-update-icon-cache -q -t -f /usr/share/icons/hicolor || true
fi
exit 0
EOF
chmod 755 "${PKG_ROOT}/DEBIAN/postinst"

OUT_DEB="${OUT_DIR}/drivedeck_${VERSION}_all.deb"
dpkg-deb --root-owner-group --build "${PKG_ROOT}" "${OUT_DEB}"
ls -lh "${OUT_DEB}"
