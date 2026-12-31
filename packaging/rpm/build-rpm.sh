#!/usr/bin/env bash
# Build a Fedora / RHEL / Rocky / Alma / openSUSE .rpm package using rpmbuild.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
VERSION="${1:-$(python3 -c "import sys; sys.path.insert(0, '${ROOT_DIR}'); import drivedeck; print(drivedeck.__version__)")}"
OUT_DIR="${ROOT_DIR}/dist"
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT

mkdir -p "$OUT_DIR" "${STAGE}/"{BUILD,RPMS,SOURCES,SPECS,SRPMS}

SRC_TREE="${STAGE}/drivedeck-${VERSION}"
mkdir -p "$SRC_TREE"
cp -a "${ROOT_DIR}/drivedeck" "${ROOT_DIR}/packaging" "${ROOT_DIR}/drivedeck-launch" \
  "${ROOT_DIR}/install.sh" "${ROOT_DIR}/LICENSE" "${ROOT_DIR}/README.md" "${ROOT_DIR}/pyproject.toml" \
  "$SRC_TREE/"
find "$SRC_TREE" -type d -name '__pycache__' -exec rm -rf {} +

tar -C "$STAGE" -czf "${STAGE}/SOURCES/drivedeck-${VERSION}.tar.gz" "drivedeck-${VERSION}"
sed -E "s/^Version:.*/Version:        ${VERSION}/" \
  "${ROOT_DIR}/packaging/rpm/drivedeck.spec" > "${STAGE}/SPECS/drivedeck.spec"

rpmbuild --define "_topdir ${STAGE}" --define "dist %{nil}" -bb "${STAGE}/SPECS/drivedeck.spec"
cp -v "${STAGE}"/RPMS/noarch/drivedeck-"${VERSION}"-*.rpm "${OUT_DIR}/"
ls -lh "${OUT_DIR}"/drivedeck-"${VERSION}"-*.rpm
