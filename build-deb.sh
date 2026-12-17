#!/bin/sh
# Builds archive-fixer_<version>_all.deb from this source tree. Needs dpkg-deb.
set -e
cd "$(dirname "$0")"
VERSION=$(grep '^Version:' packaging/control | cut -d' ' -f2)
CODE_VERSION=$(sed -n 's/^__version__ = "\(.*\)"/\1/p' src/archive_fixer_core.py)
if [ "$VERSION" != "$CODE_VERSION" ]; then
    echo "Version mismatch: packaging/control says $VERSION, the code says $CODE_VERSION" >&2
    exit 1
fi
PKG="build/archive-fixer_${VERSION}_all"

rm -rf build
mkdir -p "$PKG/DEBIAN" "$PKG/usr/bin" "$PKG/usr/lib/archive-fixer" \
         "$PKG/usr/share/applications" "$PKG/usr/share/icons" "$PKG/usr/share/doc/archive-fixer"

cp bin/archive-fixer "$PKG/usr/bin/"
cp src/archive_fixer.py src/archive_fixer_core.py "$PKG/usr/lib/archive-fixer/"
cp data/org.xenowood.ArchiveFixer.desktop "$PKG/usr/share/applications/"
cp -r data/icons/hicolor "$PKG/usr/share/icons/"
cp packaging/copyright "$PKG/usr/share/doc/archive-fixer/copyright"
cp packaging/control packaging/postinst packaging/postrm "$PKG/DEBIAN/"
echo "Installed-Size: $(du -sk "$PKG/usr" | cut -f1)" >> "$PKG/DEBIAN/control"

find "$PKG" -type d -exec chmod 755 {} +
find "$PKG/usr" -type f -exec chmod 644 {} +
chmod 755 "$PKG/usr/bin/archive-fixer" "$PKG/DEBIAN/postinst" "$PKG/DEBIAN/postrm"

dpkg-deb --build --root-owner-group "$PKG" "build/archive-fixer_${VERSION}_all.deb"
echo "Built build/archive-fixer_${VERSION}_all.deb"
