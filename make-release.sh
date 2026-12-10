#!/bin/sh
# Builds the user download dist/SubCast-<version>.zip from the committed files.
# Usage: sh make-release.sh   (run inside the repo, after committing)
set -e
cd "$(dirname "$0")"
version=$(sed -n 's/^VERSION = "\(.*\)"/\1/p' subcast.py)
[ -n "$version" ] || { echo "VERSION not found in subcast.py"; exit 1; }
mkdir -p dist
out="dist/SubCast-$version.zip"
git archive --format=zip --prefix=SubCast/ -o "$out" HEAD
echo "Built $out"
