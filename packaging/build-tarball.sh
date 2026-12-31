#!/usr/bin/env bash
# Build a universal distro-independent portable tarball (.tar.gz).
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VERSION="${1:-$(python3 -c "import sys; sys.path.insert(0, '${ROOT_DIR}'); import drivedeck; print(drivedeck.__version__)")}"
OUT_DIR="${ROOT_DIR}/dist"
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT

mkdir -p "$OUT_DIR"
SRC_TREE="${STAGE}/drivedeck-${VERSION}"
mkdir -p "$SRC_TREE"
cp -a "${ROOT_DIR}/drivedeck" "${ROOT_DIR}/packaging" "${ROOT_DIR}/drivedeck-launch" \
  "${ROOT_DIR}/install.sh" "${ROOT_DIR}/LICENSE" "${ROOT_DIR}/README.md" "${ROOT_DIR}/pyproject.toml" \
  "$SRC_TREE/"
find "$SRC_TREE" -type d -name '__pycache__' -exec rm -rf {} +
chmod 755 "${SRC_TREE}/drivedeck-launch" "${SRC_TREE}/install.sh" "${SRC_TREE}/drivedeck/actions/helper.py"

OUT_TGZ="${OUT_DIR}/drivedeck-${VERSION}-linux-any.tar.gz"
tar -C "$STAGE" -czf "$OUT_TGZ" "drivedeck-${VERSION}"
ls -lh "$OUT_TGZ"
