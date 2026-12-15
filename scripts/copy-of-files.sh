#!/usr/bin/env bash
# Prints, NUL-separated and relative to the working directory, every tracked Go
# or TypeScript file with a line whose first text is a copy-of marker comment.
# ci.yaml's detect job and copy-of job both read this list, so the job runs
# exactly when the checker has a marker to check. Fixtures (testdata/),
# vendored code and installed packages are not the repository's own copies.
set -euo pipefail

status=0
git grep -lzIE '^[[:space:]]*//[[:space:]]*copy-of:' -- \
  '*.go' '*.ts' '*.tsx' '*.mts' '*.cts' \
  ':(exclude,glob)**/node_modules/**' \
  ':(exclude,glob)**/vendor/**' \
  ':(exclude,glob)**/testdata/**' || status=$?
# git grep exits 1 when nothing matched.
[ "$status" -le 1 ] || exit "$status"
