#!/usr/bin/env bash
# The rules of the files a Go module opts into more CI with, .go-os,
# .go-test-tags and .go-test-reads, one owner for every site that reads them; source it (it sets
# no shell options). Each file is one line, blank lines and the line's outer
# whitespace ignored. Neither reader echoes the file: a `::` line in it would
# run as a workflow command. A byte outside printable ASCII and whitespace is
# refused first, as grep under a UTF-8 locale drops such a line.

# go_os_list <module dir>: each OS beyond linux the module's .go-os declares,
# sorted, one per line, and nothing when the index has no .go-os there; status
# 0. Read from the index, so a symlink is refused rather than followed. On
# status 1 stdout is the sentence naming the file and its rule.
go_os_list() {
  local f=.go-os mode goos=''
  [ "$1" = . ] || f="$1/.go-os"
  mode=$(git -C "$1" ls-files -s -- .go-os) || {
    printf '%s could not be read from the index' "$f"
    return 1
  }
  mode=$(awk -F'\t' '$2 == ".go-os" { print substr($1, 1, 6) }' <<<"$mode")
  [ -n "$mode" ] || return 0
  if [ "$mode" != 100644 ] && [ "$mode" != 100755 ]; then
    printf '%s must be a regular file, not a symlink' "$f"
    return 1
  fi
  if [ "$(git -C "$1" show :./.go-os | LC_ALL=C tr -d '[:print:][:space:]' | wc -c)" -eq 0 ]; then
    goos=$(git -C "$1" show :./.go-os | grep -v '^[[:space:]]*$' | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//') || true
  fi
  if ! grep -Eqx '(darwin|windows)(,(darwin|windows))*' <<<"$goos" \
    || [ "$(printf '%s\n' "$goos" | wc -l)" -ne 1 ] \
    || [ -n "$(tr , '\n' <<<"$goos" | sort | uniq -d)" ]; then
    printf '%s must hold one line of comma-separated GOOS names, %s' "$f" \
      'each darwin or windows and none twice, such as windows or darwin,windows'
    return 1
  fi
  tr , '\n' <<<"$goos" | sort
}

# go_test_reads <module dir> <module dirs>: each module dir the module's
# .go-test-reads names, sorted, one per line, and nothing when the index has no
# .go-test-reads there; status 0. Each name is one of <module dirs> (one per
# line, repository-relative) other than the module itself, and the deepest
# module owning files the module's tests read by path, so a pull request that
# changes them runs those tests. Read from the index, so a symlink is refused
# rather than followed. On status 1 stdout is the sentence naming the file and
# its rule.
go_test_reads() {
  local f=.go-test-reads mode reads='' names r
  [ "$1" = . ] || f="$1/.go-test-reads"
  if ! mode=$(git -C "$1" ls-files -s -- .go-test-reads) \
    || ! mode=$(awk -F'\t' '$2 == ".go-test-reads" { print substr($1, 1, 6) }' <<<"$mode"); then
    printf '%s could not be read from the index' "$f"
    return 1
  fi
  [ -n "$mode" ] || return 0
  if [ "$mode" != 100644 ] && [ "$mode" != 100755 ]; then
    printf '%s must be a regular file, not a symlink' "$f"
    return 1
  fi
  if [ "$(git -C "$1" show :./.go-test-reads | LC_ALL=C tr -d '[:print:][:space:]' | wc -c)" -eq 0 ]; then
    reads=$(git -C "$1" show :./.go-test-reads | grep -v '^[[:space:]]*$' | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//') || true
  fi
  if ! grep -Eqx '[A-Za-z0-9._/-]+(,[A-Za-z0-9._/-]+)*' <<<"$reads" \
    || [ "$(printf '%s\n' "$reads" | wc -l)" -ne 1 ] \
    || ! names=$(tr , '\n' <<<"$reads") || ! names=$(sort <<<"$names") \
    || [ -n "$(uniq -d <<<"$names")" ]; then
    printf '%s must hold one line of comma-separated module dirs, %s' "$f" \
      'each named once, such as httpclient or httpclient,secretscan'
    return 1
  fi
  while IFS= read -r r; do
    if [ "$r" = "$1" ] || ! grep -qxF -- "$r" <<<"$2"; then
      printf '%s names a dir that is not another module of this repository' "$f"
      return 1
    fi
  done <<<"$names"
  printf '%s\n' "$names"
}

# go_test_tags <module dir>: the comma-separated build tags the module's
# .go-test-tags names, and nothing when the dir has no such file; status 0. On
# status 1 stdout is the sentence naming the file and its rule. noui is refused:
# go-ci.yaml's Test (noui) step owns that build.
go_test_tags() {
  local f=.go-test-tags tags=''
  [ "$1" = . ] || f="$1/.go-test-tags"
  [ -f "$f" ] || return 0
  if [ "$(LC_ALL=C tr -d '[:print:][:space:]' <"$f" | wc -c)" -eq 0 ]; then
    tags=$(grep -v '^[[:space:]]*$' "$f" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//') || true
  fi
  if ! grep -Eqx '[A-Za-z0-9_.]+(,[A-Za-z0-9_.]+)*' <<<"$tags" || [ "$(printf '%s\n' "$tags" | wc -l)" -ne 1 ]; then
    printf "%s must hold one line of comma-separated Go build tags (letters, digits, '_' and '.'), such as integration" "$f"
    return 1
  fi
  if [[ ",$tags," == *,noui,* ]]; then
    printf 'remove noui from %s: the Test (noui) step runs the noui build' "$f"
    return 1
  fi
  printf '%s\n' "$tags"
}
