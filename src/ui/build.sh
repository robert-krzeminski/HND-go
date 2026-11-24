#!/bin/sh
# Compile the ui: typescript -> dist/*.js, then copy the static assets in.
set -eu
cd "$(dirname "$0")"

TSC=""
if [ -x node_modules/.bin/tsc ]; then
	TSC=node_modules/.bin/tsc
elif command -v tsc >/dev/null 2>&1; then
	TSC=tsc
else
	echo "typescript not found: run 'npm install --offline' in ui/" >&2
	exit 1
fi

rm -rf dist
mkdir -p dist
"$TSC" -p tsconfig.json
cp assets/index.html assets/style.css dist/
echo "ui built: $(ls dist | tr '\n' ' ')"
