#!/usr/bin/env bash
# The Go module path rule, one owner for every site that reads or asserts it;
# source it (it sets no shell options). A /vN path resolves at the tags vN.*
# alone and a suffixless path at v0 and v1 (semantic import versioning,
# https://go.dev/ref/mod#major-version-suffixes), so the path picks the major.
# shellcheck source=SCRIPTDIR/gha-log.sh
. "$(dirname -- "${BASH_SOURCE[0]}")/gha-log.sh"

# go_module_path: a go.mod on stdin -> its module path on stdout, status 0. On
# status 1 stdout is "<code>\t<sentence>": the refusal code a consumer keys on
# (docs/workflows.md "Module path refusal codes") and the edit that repairs it.
go_module_path() {
  local answer shape detail
  # The module-line forms a path is read out of: `module <path>` unquoted on one
  # line, `module "<path>"` double-quoted, and a factored `module (` block whose
  # single inner line holds either, each possibly with leading whitespace, a
  # `//` comment and CRLF endings; in all three the path is non-empty and carries
  # no whitespace, quote character, parenthesis or double-quoted backslash. Any
  # other shape is refused, a half-read path numbering a release nothing can fetch.
  answer="$(awk -v Q="'" '
    function trim(s) { sub(/^[ \t]+/, "", s); sub(/[ \t]+$/, "", s); return s }
    function text(s, i) { s = $1; for (i = 2; i <= NF; i++) s = s " " $i; return s }
    function hasquote(s) { return index(s, "\"") || index(s, "`") || index(s, Q) }
    # Stripping // blind truncates a path at its own double slash.
    function decomment(s, i, q, c) {
      for (i = 1; i <= length(s); i++) {
        c = substr(s, i, 1)
        if (c == "\"") q = !q
        else if (!q && c == "/" && substr(s, i + 1, 1) == "/") return substr(s, 1, i - 1)
      }
      return s
    }
    # The path token out of <rest>; DETAIL is the path on "ok" and what the
    # sentence quotes otherwise. Quotes decide where a path ends, not fields.
    function pathof(rest, i, tail, c) {
      c = substr(rest, 1, 1)
      if (c == "`") return "quotingbacktick"
      if (c == Q) return "quotingsingle"
      if (c != "\"") {
        if (rest ~ /[ \t]/) return "extra"
        DETAIL = rest
        if (DETAIL ~ /[()]/) return "parenpath"
        return hasquote(DETAIL) ? "pathquote" : "ok"
      }
      i = index(substr(rest, 2), "\"")
      if (i == 0) { DETAIL = rest; return "unclosedquote" }
      DETAIL = substr(rest, 2, i - 1)
      if (index(DETAIL, "\\")) { DETAIL = rest; return "quotedescape" }
      tail = trim(substr(rest, i + 2))
      if (tail != "") return "extra"
      if (DETAIL == "") return "emptypath"
      if (DETAIL ~ /[ \t]/) return "quotedspace"
      if (DETAIL ~ /[()]/) return "parenpath"
      return hasquote(DETAIL) ? "pathquote" : "ok"
    }
    function refuse(s, d) { printf "%s\t%s\n", s, d; answered = 1; exit }
    # Held, not refused: END names an unclosed block ahead of a line inside it.
    function hold(s, d) { if (held == "") { held = s; helddetail = d } }
    { sub(/\r$/, ""); $0 = decomment($0) }
    NF == 0 { next }
    # A bare `module` line is one shape when the next line opens the block the
    # author meant to open on it, another when it does not: the edit differs.
    pending { refuse(trim($0) ~ /^\(/ ? "parennext" : "bare", "") }
    inblock {
      if ($1 == ")") { if (paths == opened) hold("blocknopath", ""); inblock = 0; next }
      if (paths > 0) { hold("repeated", ""); next }
      shape = pathof(trim($0))
      if (shape == "extra") { hold("blockline", text()); next }
      if (shape != "ok") { hold(shape, DETAIL); next }
      paths++
      path = DETAIL
      next
    }
    $1 == "module" {
      mods++
      if (NF == 1) { pending = 1; next }
      rest = $0
      sub(/^[ \t]*module[ \t]*/, "", rest)
      rest = trim(rest)
      if (rest == "(") { inblock = 1; opened = paths; next }
      if (rest ~ /^\(/) refuse("parenline", text())
      shape = pathof(rest)
      if (shape == "extra") refuse("extra", text())
      if (shape != "ok") refuse(shape, DETAIL)
      paths++
      path = DETAIL
      next
    }
    END {
      if (answered) exit
      if (pending) { print "bare\t"; exit }
      if (inblock) { print "unterminated\t"; exit }
      if (held != "") { printf "%s\t%s\n", held, helddetail; exit }
      if (paths > 1) { print "repeated\t"; exit }
      if (paths == 0) { printf "%s\t\n", mods ? "blocknopath" : "nodirective"; exit }
      printf "ok\t%s\n", path
    }
  ')"
  IFS=$'\t' read -r shape detail <<<"$answer"
  case "$shape" in
    ok)
      printf '%s' "$detail"
      return 0
      ;;
    nodirective)
      printf "manifest.no-directive\tcarries no module directive. Add a 'module <path>' line naming the import path of this module, then re-release."
      ;;
    bare)
      printf "manifest.bare-directive\twrites a bare 'module' directive with no path on the line. Write 'module <path>' naming the import path of this module, then re-release."
      ;;
    parennext)
      printf "manifest.block-opened-below\twrites a bare 'module' directive and opens its factored block on the line below. A factored block ends its module line with the '(': write 'module (' and keep the path on its own line inside the block, then re-release."
      ;;
    extra)
      printf "manifest.extra-tokens\twrites the module directive '%s', which carries more than the module path. A module line carries the path alone: write 'module <path>', then re-release." "$detail"
      ;;
    blockline)
      printf "manifest.block-line-not-a-path\twrites the line '%s' inside its factored 'module (' block, where the path alone is read. Close the block above that line, or move the line out of the block, then re-release." "$detail"
      ;;
    quotedspace)
      printf "manifest.path-has-space\tdeclares the quoted module path '%s', which carries whitespace. No import path holds whitespace, so nothing can fetch this module: write the path without it, then re-release." "$detail"
      ;;
    unclosedquote)
      printf "manifest.quote-unclosed\topens a quoted module path it never closes, as '%s'. Close the quote on the same line, then re-release." "$detail"
      ;;
    quotingbacktick)
      printf "manifest.quoting-backtick\topens its module path with a backtick quote, which is read as part of no path. The path is read unquoted or in double quotes and in no other quoting: write 'module <path>' unquoted on one line, then re-release."
      ;;
    quotingsingle)
      printf "manifest.quoting-single\topens its module path with a single quote, which is read as part of no path. The path is read unquoted or in double quotes and in no other quoting: write 'module <path>' unquoted on one line, then re-release."
      ;;
    quotedescape)
      printf "manifest.quoted-escape\tdeclares the quoted module path '%s', which carries a backslash escape. The parser interprets no escape, so it reads no path out of this line rather than guessing which path it means: write 'module <path>' unquoted on one line, then re-release." "$detail"
      ;;
    emptypath)
      printf "manifest.path-empty\tdeclares an empty quoted module path, so it declares no module path at all. Write 'module <path>' naming the import path of this module, then re-release."
      ;;
    pathquote)
      printf "manifest.path-has-quote\tdeclares the module path '%s', which carries a quote character: no module path holds one. Write the path without it, then re-release." "$detail"
      ;;
    parenline)
      printf "manifest.path-parenthesised\twraps its module path in parentheses on the module line, as '%s'. Write 'module <path>' with no parentheses, or leave the '(' as the last token on the line and put the path on its own line inside the block, then re-release." "$detail"
      ;;
    parenpath)
      printf "manifest.path-has-paren\tdeclares the module path '%s', which carries a parenthesis: no module path holds one. Write the path without it, then re-release." "$detail"
      ;;
    blocknopath)
      printf "manifest.block-no-path\topens a factored 'module (' block that declares no path before it closes, so it declares no module path at all. Write the path on its own line inside the block, or replace the block with a single 'module <path>' line, then re-release."
      ;;
    unterminated)
      printf "manifest.block-unterminated\topens a factored 'module (' block it never closes. Close the block with ')' on its own line, then re-release."
      ;;
    repeated)
      printf "manifest.repeated-directive\tdeclares more than one module path. Keep the one path this module is imported by, delete the rest, then re-release."
      ;;
    *)
      printf "manifest.unclassified\tcarries a module directive the parser refused as '%s' and named no repair for, which is a defect in scripts/go-module-path.sh." "$shape"
      ;;
  esac
  return 1
}

# module_major_refusal <go.mod path> <module path> <major> <version> ->
# "<code>\t<sentence>" for a version whose major the module path cannot carry.
# Its last clause names the two cases where a breaking marker not scoped to this
# module still raises this version (scope-attribution.sh), so a lane that did
# not break can see the move is not its own.
module_major_refusal() {
  printf "module-path.major-outside\t%s module path '%s' must end in /v%s to release %s (Go semantic import versioning). Add the /v%s suffix to the module directive and rewrite internal imports, then re-release. A breaking marker whose conventional-commit scope names no lane, or names a lane whose own release counts no change from that commit, raises this version too, and where that is the subject in the range, this module's own API may be unchanged and the path move is not the fix." \
    "$1" "$2" "$3" "$4" "$3"
}

# verify_module_path <go.mod path> <expected path without /vN> <version> <major>:
# status 0 when the module path can publish <version>, 1 with an error
# annotation carrying the code when it cannot; <major> may be empty or
# non-numeric. The base-path half holds at EVERY version, so no early exit.
verify_module_path() {
  local file="$1" base="$2" version="$3" major="$4" modpath expected="$2" code refusal
  if ! modpath="$(go_module_path <"$file")"; then
    IFS=$'\t' read -r code refusal <<<"$modpath"
    gha_annotate error '[%s] %s cannot release %s: it %s' "${code}" "${file}" "${version}" "${refusal}"
    return 1
  fi
  case "$major" in
    '' | *[!0-9]*)
      gha_annotate notice "'%s' has no numeric major, so only the base-path rule applies" "${version}"
      ;;
    *)
      if [ "$major" -ge 2 ]; then
        expected="${base}/v${major}"
        # A path naming this module at the wrong major has its own code.
        case "$modpath" in
          "$expected") : ;;
          "$base" | "$base"/v[0-9]*)
            IFS=$'\t' read -r code refusal <<<"$(module_major_refusal "$file" "$modpath" "$major" "$version")"
            gha_annotate error '[%s] %s' "${code}" "${refusal}"
            return 1
            ;;
        esac
      fi
      ;;
  esac
  if [ "$modpath" != "$expected" ]; then
    gha_annotate error "[module-path.mismatch] %s module path '%s' must be '%s' to release %s. A module is imported at its own path, so the directive has to name this repository. Fix the module directive (and internal imports for a /vN major), then re-release." \
      "${file}" "${modpath}" "${expected}" "${version}"
    return 1
  fi
  printf "ok: %s module path '%s' matches '%s' (%s)\n" "$file" "$modpath" "$expected" "$version"
}
