#!/bin/sh
# Installs 7-Zip, which reads the archives the Downloads window opens (dlui/media/unpack.py): its
# author's own build, checked against its hash: for the image, for CI, and to run dl-ui without
# one. A distribution's may leave RAR out, whose licence isn't free (Alpine's does).
#
#   install.sh [DESTDIR]    installs DESTDIR/usr/bin/7zz (DESTDIR: / by default), and its licence
#
# Needs curl, sha256sum, and tar with xz. To update it: the version, and both hashes, of the
# builds it links to from https://7-zip.org/download.html.
set -eu

VERSION=26.06
case $(uname -m) in
  x86_64)
    arch=x64
    SHA256=2b539cf067b2ad48e1baa5093dbaa8818b73542d1222a0ffde9dc5f2922ea62e ;;
  aarch64 | arm64)
    arch=arm64
    SHA256=edcc408aacce77da5223728f2eceb5e9f6dc713b8a9df934ad21e2a7f7560627 ;;
  *)
    echo "no 7-Zip for $(uname -m) here" >&2
    exit 1 ;;
esac

destdir=${1:-/}
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

file="7z$(echo "$VERSION" | tr -d .)-linux-$arch.tar.xz"
curl -fsSL --retry 3 --retry-all-errors -o "$work/7zip.tar.xz" \
  "https://github.com/ip7z/7zip/releases/download/$VERSION/$file"
echo "$SHA256  $work/7zip.tar.xz" | sha256sum -c -

# (7zzs: the one that needs no library, so that it runs on any Linux, musl's too)
mkdir -p "$destdir/usr/bin" "$destdir/usr/share/licenses/7zip"
tar -xJf "$work/7zip.tar.xz" -C "$work" 7zzs License.txt
install -m 755 "$work/7zzs" "$destdir/usr/bin/7zz"
install -m 644 "$work/License.txt" "$destdir/usr/share/licenses/7zip/License.txt"
"$destdir/usr/bin/7zz" i | grep -q '7-Zip'
