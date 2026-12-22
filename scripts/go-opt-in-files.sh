#!/usr/bin/env bash
# The rules of the files a Go module opts into more CI with, .go-os,
# .go-test-tags and .go-test-reads, one owner for every site that reads them;
# source it (it sets no shell options). Each file is one line, blank lines and
# the line's outer whitespace ignored. No reader echoes the file: a `::` line in
# it would run as a workflow command. A byte outside printable ASCII and
# whitespace is refused, as grep under a UTF-8 locale drops such a line. Every
# step that reads or splits a file is checked, so a failing tool refuses it.

# opt_in_line: stdin's one line, its outer whitespace trimmed and blank lines
# dropped; status 1 and nothing printed when a byte is outside printable ASCII
# and whitespace or the lines left are not exactly one.
opt_in_line() {
  LC_ALL=C awk '
    /[^[:print:][:space:]]/ { bad = 1 }
    { sub(/^[[:space:]]+/, ""); sub(/[[:space:]]+$/, "") }
    $0 != "" { n++; line = $0 }
    END { if (bad || n != 1) exit 1; print line }'
}

# opt_in_names: the comma-separated names of stdin's one line, sorted, one per
# line; status 1 when a name is given twice.
opt_in_names() {
  local names
  names=$(LC_ALL=C awk -F, '{ for (i = 1; i <= NF; i++) if (seen[$i]++) exit 1; else print $i }') \
    && LC_ALL=C sort <<<"$names"
}

# opt_in_index <module dir> <file name>: opt_in_line of the file as the index
# holds it, and nothing with status 0 when the index has no such file there.
# Status 1 with the sentence naming the file when it cannot be read or is a
# symlink; status 2 when opt_in_line refuses it.
opt_in_index() {
  local f=$2 entry mode line rc=0
  [ "$1" = . ] || f="$1/$2"
  if ! entry=$(git -C "$1" ls-files -s -- "$2") \
    || ! mode=$(awk -F'\t' -v f="$2" '$2 == f { print substr($1, 1, 6) }' <<<"$entry"); then
    printf '%s could not be read from the index' "$f"
    return 1
  fi
  [ -n "$mode" ] || return 0
  if [ "$mode" != 100644 ] && [ "$mode" != 100755 ]; then
    printf '%s must be a regular file, not a symlink' "$f"
    return 1
  fi
  line=$(
    git -C "$1" show ":./$2" | opt_in_line
    s=("${PIPESTATUS[@]}")
    exit $((s[0] ? 3 : s[1]))
  ) || rc=$?
  case $rc in
    0) printf '%s\n' "$line" ;;
    3)
      printf '%s could not be read from the index' "$f"
      return 1
      ;;
    *) return 2 ;;
  esac
}

# go_os_list <module dir>: each OS beyond linux the module's .go-os declares,
# sorted, one per line, and nothing when the index has no .go-os there; status
# 0. Read from the index, so a symlink is refused rather than followed. On
# status 1 stdout is the sentence naming the file and its rule.
go_os_list() {
  local f=.go-os goos names rc=0
  [ "$1" = . ] || f="$1/.go-os"
  goos=$(opt_in_index "$1" .go-os) || rc=$?
  if [ "$rc" -eq 1 ]; then
    printf '%s' "$goos"
    return 1
  fi
  if [ "$rc" -eq 0 ] && [ -z "$goos" ]; then return 0; fi
  if [ "$rc" -ne 0 ] || ! grep -Eqx '(darwin|windows)(,(darwin|windows))*' <<<"$goos" \
    || ! names=$(opt_in_names <<<"$goos"); then
    printf '%s must hold one line of comma-separated GOOS names, %s' "$f" \
      'each darwin or windows and none twice, such as windows or darwin,windows'
    return 1
  fi
  printf '%s\n' "$names"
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
  local f=.go-test-reads reads names r rc=0
  [ "$1" = . ] || f="$1/.go-test-reads"
  reads=$(opt_in_index "$1" .go-test-reads) || rc=$?
  if [ "$rc" -eq 1 ]; then
    printf '%s' "$reads"
    return 1
  fi
  if [ "$rc" -eq 0 ] && [ -z "$reads" ]; then return 0; fi
  if [ "$rc" -ne 0 ] || ! grep -Eqx '[A-Za-z0-9._/-]+(,[A-Za-z0-9._/-]+)*' <<<"$reads" \
    || ! names=$(opt_in_names <<<"$reads"); then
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

# go_tags_change_files <tags>: whether building the module in the working
# directory with the comma-separated build tags changes which files go list
# leaves out of its packages. Status 0 prints the change, `<` lines without the
# tags and `>` lines with them; 1 means no change, 2 that go list failed.
go_tags_change_files() {
  local files='{{.ImportPath}}:{{range .IgnoredGoFiles}} {{.}}{{end}}{{range .IgnoredOtherFiles}} {{.}}{{end}}' plain tagged
  plain=$(go list -e -f "$files" ./...) && tagged=$(go list -e -tags "$1" -f "$files" ./...) || return 2
  [ "$plain" != "$tagged" ] || return 1
  diff <(printf '%s\n' "$plain") <(printf '%s\n' "$tagged") | grep '^[<>]' || true
}

# go_test_tags <module dir>: the comma-separated build tags the module's
# .go-test-tags names, and nothing when the dir has no such file; status 0. On
# status 1 stdout is the sentence naming the file and its rule. noui is refused:
# go-ci.yaml's Test (noui) step owns that build.
go_test_tags() {
  local f=.go-test-tags tags
  [ "$1" = . ] || f="$1/.go-test-tags"
  [ -f "$f" ] || return 0
  if ! tags=$(opt_in_line <"$f") || ! grep -Eqx '[A-Za-z0-9_.]+(,[A-Za-z0-9_.]+)*' <<<"$tags"; then
    printf "%s must hold one line of comma-separated Go build tags (letters, digits, '_' and '.'), such as integration" "$f"
    return 1
  fi
  if [[ ",$tags," == *,noui,* ]]; then
    printf 'remove noui from %s: the Test (noui) step runs the noui build' "$f"
    return 1
  fi
  printf '%s\n' "$tags"
}
