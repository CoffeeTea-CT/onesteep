#!/bin/bash
set -euo pipefail
source_dir="$(cd "$(dirname "$0")" && pwd)"
build_dir="$HOME/Library/Caches/Steep/build.nosync"
mkdir -p "$build_dir"
stage="$(mktemp -d "$build_dir/editor.XXXXXX")"
trap 'rm -rf "$stage"' EXIT
cp "$source_dir"/{entry.js,package.json,package-lock.json} "$stage/"
cd "$stage"
npm ci --no-fund --no-audit
node_modules/.bin/esbuild entry.js --bundle --minify --platform=browser --format=iife \
  --target=safari16.4 --legal-comments=eof --outfile="$source_dir/../ui/vendor-editor.js"
