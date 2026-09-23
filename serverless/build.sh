#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SERVERLESS="$REPO_ROOT/serverless"
SHARED="$REPO_ROOT/shared"
BUILD_DIR="$SERVERLESS/.build"
ZIP_OUT="$SERVERLESS/lambda.zip"

echo "==> cleaning build dir"
rm -rf "$BUILD_DIR" "$ZIP_OUT"
mkdir -p "$BUILD_DIR"

echo "==> installing dependencies (linux/x86_64 wheels for Lambda)"
pip3 install \
  -r "$SERVERLESS/requirements.txt" \
  -t "$BUILD_DIR" \
  --platform manylinux2014_x86_64 \
  --only-binary=:all: \
  --python-version 3.12 \
  --implementation cp \
  --quiet

echo "==> copying handler and shared pipeline"
cp "$SERVERLESS/handler.py" "$BUILD_DIR/handler.py"
mkdir -p "$BUILD_DIR/shared"
cp "$SHARED/pipeline.py"    "$BUILD_DIR/shared/pipeline.py"
touch "$BUILD_DIR/shared/__init__.py"

echo "==> zipping"
cd "$BUILD_DIR"
zip -r "$ZIP_OUT" . -x "*.pyc" -x "*/__pycache__/*" > /dev/null

echo "==> done: $ZIP_OUT ($(du -sh "$ZIP_OUT" | cut -f1))"
