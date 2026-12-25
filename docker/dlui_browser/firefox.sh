#!/bin/sh
# Mozilla's own Firefox for Linux (x86_64), as it comes: its release's tarball, checked against
# Mozilla's signature, unpacked and left alone. Mozilla lets it be handed on under its name only
# so: what dl-ui sets is beside it, in /etc/firefox/policies and in each run's profile.
#
#   firefox.sh VERSION FOLDER    unpacks FOLDER/firefox
#
# FIREFOX_SITE: Mozilla's releases somewhere else than on archive.mozilla.org (a mirror).
# Needs curl, gpg, tar and xz.
set -eu

version=$1 folder=$2
[ "$(uname -m)" = x86_64 ] || { echo "The browser's image is for x86_64 alone (docs/BROWSER.md)"; exit 1; }
site=${FIREFOX_SITE:-https://archive.mozilla.org/pub/firefox/releases}
# Mozilla Software Releases <release@mozilla.com>, the primary key's: the one that signs changes
# every other year, and is signed by it
FINGERPRINT=14F26682D0916CDD81E37B6D61B7B526D98F0353

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
name="firefox-$version.tar.xz"
for file in "linux-x86_64/en-US/$name" "linux-x86_64/en-US/$name.asc" KEY; do
  curl -fsSL --retry 3 --retry-all-errors -o "$work/$(basename "$file")" "$site/$version/$file"
done

# A good signature, by the key of that fingerprint (VALIDSIG ends with the primary key's)
export GNUPGHOME="$work/gnupg"
mkdir -m 700 "$GNUPGHOME"
gpg --batch --quiet --import "$work/KEY"
gpg --batch --status-fd 1 --verify "$work/$name.asc" "$work/$name" > "$work/status"
grep -q '^\[GNUPG:\] GOODSIG ' "$work/status"
grep -q "^\[GNUPG:\] VALIDSIG .* $FINGERPRINT\$" "$work/status"

mkdir -p "$folder"
tar -xJf "$work/$name" -C "$folder"
grep -qx "Version=$version" "$folder/firefox/application.ini"
