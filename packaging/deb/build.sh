#!/bin/sh
# Build tidemark_<version>_all.deb from the source tree.
#
#   packaging/deb/build.sh            -> dist/tidemark_<version>_all.deb
#
# The package holds the wheel plus launchers, a desktop entry and an icon. The
# post-install step creates a private virtual environment under /opt/tidemark
# and installs the wheel and its dependencies (including PySide6) from PyPI, so
# installing needs an internet connection and Python 3.11 or newer.
set -eu

here=$(cd "$(dirname "$0")" && pwd)
root=$(cd "$here/../.." && pwd)
cd "$root"

version=$(python3 - <<'PY'
import re, pathlib
text = pathlib.Path("pyproject.toml").read_text()
print(re.search(r'^version = "([^"]+)"', text, re.M).group(1))
PY
)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
pkg="$work/tidemark_${version}_all"

mkdir -p "$pkg/DEBIAN" "$pkg/usr/lib/tidemark" "$pkg/usr/share/applications" \
         "$pkg/usr/share/icons/hicolor/scalable/apps" "$pkg/usr/share/doc/tidemark" \
         "$pkg/usr/bin"

python3 -m pip wheel . --no-deps -w "$work/wheel" >/dev/null
cp "$work"/wheel/tidemark-*.whl "$pkg/usr/lib/tidemark/"
wheel_name=$(basename "$work"/wheel/tidemark-*.whl)

# Launchers resolve into the private venv created by postinst.
for cmd in tidemark tidemark-gui; do
  ln -s "/opt/tidemark/venv/bin/$cmd" "$pkg/usr/bin/$cmd"
done

cp "$here/tidemark.desktop" "$pkg/usr/share/applications/tidemark.desktop"
cp "$here/tidemark.svg" "$pkg/usr/share/icons/hicolor/scalable/apps/tidemark.svg"
cp LICENSE "$pkg/usr/share/doc/tidemark/copyright"
cp CHANGELOG.md "$pkg/usr/share/doc/tidemark/"

sed -e "s/@VERSION@/$version/" "$here/control" > "$pkg/DEBIAN/control"
sed -e "s/@WHEEL@/$wheel_name/" "$here/postinst" > "$pkg/DEBIAN/postinst"
cp "$here/prerm" "$pkg/DEBIAN/prerm"
chmod 0755 "$pkg/DEBIAN/postinst" "$pkg/DEBIAN/prerm"

mkdir -p dist
dpkg-deb --root-owner-group --build "$pkg" "dist/tidemark_${version}_all.deb" >/dev/null
echo "built dist/tidemark_${version}_all.deb"
