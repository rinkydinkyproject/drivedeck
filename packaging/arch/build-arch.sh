#!/usr/bin/env bash
# Build an Arch Linux / CachyOS / Manjaro .pkg.tar.zst package from the local checkout.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
VERSION="${1:-$(python3 -c "import sys; sys.path.insert(0, '${ROOT_DIR}'); import drivedeck; print(drivedeck.__version__)")}"
OUT_DIR="${ROOT_DIR}/dist"
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT

mkdir -p "$OUT_DIR"

# Build clean source tarball expected by PKGBUILD
SRC_TREE="${STAGE}/drivedeck-${VERSION}"
mkdir -p "$SRC_TREE"
cp -a "${ROOT_DIR}/drivedeck" "${ROOT_DIR}/packaging" "${ROOT_DIR}/drivedeck-launch" \
  "${ROOT_DIR}/install.sh" "${ROOT_DIR}/LICENSE" "${ROOT_DIR}/README.md" "${ROOT_DIR}/pyproject.toml" \
  "$SRC_TREE/"
find "$SRC_TREE" -type d -name '__pycache__' -exec rm -rf {} +

tar -C "$STAGE" -czf "${STAGE}/drivedeck-${VERSION}.tar.gz" "drivedeck-${VERSION}"

# Copy PKGBUILD with local source tarball reference
sed -E \
  -e "s/^pkgver=.*/pkgver=${VERSION}/" \
  -e "s|^source=.*|source=(\"drivedeck-${VERSION}.tar.gz\")|" \
  "${ROOT_DIR}/packaging/arch/PKGBUILD" > "${STAGE}/PKGBUILD"

(
  cd "$STAGE"
  PKGDEST="$OUT_DIR" makepkg -f --nodeps --skipchecksums --noconfirm
)

ls -lh "${OUT_DIR}"/drivedeck-"${VERSION}"-*.pkg.tar.*
