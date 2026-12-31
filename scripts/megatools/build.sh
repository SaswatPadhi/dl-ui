#!/bin/sh
# Builds megatools (MEGA's files) from its source: the release's tarball, checked against
# its hash and its author's signature, made with the key of the fingerprint below, with
# dl-ui's changes beside this script (*.patch) applied: for the image, for CI, and to run
# dl-ui without one (a distro's megatools has none of them: a collection's files, say).
#
#   build.sh [DESTDIR]    installs DESTDIR/usr/bin/megatools (DESTDIR: / by default)
#
# Needs curl, gpg, sha256sum, patch, a C compiler, meson, ninja, pkg-config, and GLib's, libcurl's
# and OpenSSL's headers. To update it: the new tarball's hash, from its signed release; and the
# settings that its config file may have, if there are others (docs/megarc.txt in there), in
# dl-ui's list of them (_SETTINGS in downloaders/megatools.py).
set -eu

VERSION=1.12.3.20261204
SHA256=9b3ce406c2aa2bad1dd73619cd08289e71521a71a6ffeb067c85eb525b4823cd
# Ondrej Jirman's, megatools' author (https://xff.cz/megatools/; key: https://xff.cz/key.txt)
FINGERPRINT=EBFBDDE11FB918D44D1F56C1F9F0A873BE9777ED

destdir=${1:-/}
here=$(cd "$(dirname "$0")" && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cd "$work"

url="https://xff.cz/megatools/builds/megatools-$VERSION.tar.gz"
curl -fsSL --retry 3 --retry-all-errors -o megatools.tar.gz "$url"
curl -fsSL --retry 3 --retry-all-errors -o megatools.tar.gz.asc "$url.asc"
curl -fsSL --retry 3 --retry-all-errors -o key.asc https://xff.cz/key.txt
echo "$SHA256  megatools.tar.gz" | sha256sum -c -

# A good signature, by the key of that fingerprint (VALIDSIG ends with the primary key's)
export GNUPGHOME="$work/gnupg"
mkdir -m 700 "$GNUPGHOME"
gpg --batch --quiet --import key.asc
gpg --batch --status-fd 1 --verify megatools.tar.gz.asc megatools.tar.gz > status
grep -q '^\[GNUPG:\] GOODSIG ' status
grep -q "^\[GNUPG:\] VALIDSIG .* $FINGERPRINT\$" status

mkdir src
tar -xzf megatools.tar.gz -C src --strip-components=1
cd src
for change in "$here"/*.patch; do
  patch -p1 -i "$change"
done
# megatools alone (no man pages, nor links for its old commands' names)
meson setup --prefix=/usr --buildtype=release --strip -Dman=false -Dsymlinks=false build
meson compile -C build
DESTDIR="$destdir" meson install -C build
"$destdir/usr/bin/megatools" dl --version
