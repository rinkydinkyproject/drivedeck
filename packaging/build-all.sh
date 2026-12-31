#!/usr/bin/env bash
# Build all available Linux distro packages on the current host into dist/.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VERSION="${1:-$(python3 -c "import sys; sys.path.insert(0, '${ROOT_DIR}'); import drivedeck; print(drivedeck.__version__)")}"

echo "=== Building DriveDeck v${VERSION} packages ==="
bash "${ROOT_DIR}/packaging/build-tarball.sh" "${VERSION}"

if command -v makepkg >/dev/null 2>&1; then
  echo "--- Building Arch Linux package (.pkg.tar.zst) ---"
  bash "${ROOT_DIR}/packaging/arch/build-arch.sh" "${VERSION}"
else
  echo "[skip] makepkg not found (Arch package skipped)"
fi

if command -v dpkg-deb >/dev/null 2>&1; then
  echo "--- Building Debian/Ubuntu package (.deb) ---"
  bash "${ROOT_DIR}/packaging/debian/build-deb.sh" "${VERSION}"
else
  echo "[skip] dpkg-deb not found (Debian/Ubuntu package skipped)"
fi

if command -v rpmbuild >/dev/null 2>&1; then
  echo "--- Building Fedora/RHEL package (.rpm) ---"
  bash "${ROOT_DIR}/packaging/rpm/build-rpm.sh" "${VERSION}"
else
  echo "[skip] rpmbuild not found (Fedora/RHEL package skipped)"
fi

(
  cd "${ROOT_DIR}/dist"
  sha256sum drivedeck* > SHA256SUMS.txt 2>/dev/null || true
)
echo "=== Build outputs in ${ROOT_DIR}/dist ==="
ls -lh "${ROOT_DIR}/dist"
