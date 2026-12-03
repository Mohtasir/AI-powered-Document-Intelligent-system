#!/usr/bin/env bash
# Builds the React app into frontend/dist (served by the backend at "/").
set -euo pipefail
cd "$(dirname "$0")"
rm -rf dist && mkdir -p dist
ESBUILD="${ESBUILD:-$(command -v esbuild || echo node_modules/.bin/esbuild)}"
"$ESBUILD" src/App.jsx --bundle --minify --sourcemap --target=es2020 --jsx=automatic \
  --define:process.env.NODE_ENV=\"production\" --outfile=dist/app.js --log-level=warning
cp src/styles.css dist/app.css
cp index.html dist/index.html
echo "built $(du -h dist/app.js | cut -f1) bundle -> frontend/dist"
