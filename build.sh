#!/bin/sh
# Builds the app into out/, which SPKG packs into a signed .spkg.
# Paths in out/ must match "entrypoint" and "icon" in spkg.json.
# The app is plain Python 3 (standard library only), so building is copying.
set -eu
rm -rf out
mkdir -p out/bin out/assets
cp src/focus_timer.py out/bin/focus_timer
chmod 755 out/bin/focus_timer
cp assets/icon.png out/assets/icon.png
