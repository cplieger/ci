#!/usr/bin/env bash
# The Go module path rule, one owner for every site that reads or asserts it;
# source it (it sets no shell options). Go resolves a module path ending in /vN
# at the tags vN.* alone and a path with no suffix at v0 and v1 alone
# (https://go.dev/ref/mod#major-version-suffixes), so the major a path carries
# decides which versions it can publish. The promotion computes that version
# before any ref moves (actions/git-cliff-version/compute.sh) and the release
# run asserts it again before it tags (release.yaml), and a reader who meets
# the disagreement at either site reads the same sentence.
# shellcheck source=SCRIPTDIR/gha-log.sh
. "$(dirname -- "${BASH_SOURCE[0]}")/gha-log.sh"

# go_module_path: a go.mod on stdin -> its module path on stdout, status 0. On
# status 1 stdout holds why no path was read: the shape the file carries and the
# edit that repairs it, because an author told only that the path is unreadable
# has nothing to change. Every shape it classifies was measured against `go mod
# edit -json` on go1.27 and agrees with it, which is the point: a path is read
# out of each form go reads one out of (the one-line `module <path>`, the
# factored `module ( <path> )` block, a quoted path, a comment anywhere, CRLF
# endings) and out of no form go rejects, since numbering a release off a go.mod
# nothing can build cuts a tag no consumer can fetch. Three files go accepts are
# refused too, no module being fetchable at the path they leave: no module
# directive at all and a block closing with none are both `missing module
# declaration` to `go list -m`, and a quoted path carrying whitespace is
# `malformed module path` to it. That agreement holds over the measured shapes
# and no further, this being a shape classifier and not a go.mod lexer: a quoted
# escape passes through unescaped (https://go.dev/ref/mod#go-mod-file-module).
go_module_path() {
  local answer shape detail
  # awk answers the shape and the sentences live here: one refusal per shape,
  # because the edit differs, and a lone `(` or `//` quoted as the path would
  # name an edit the author must not make.
  answer="$(awk '
    function trim(s) { sub(/^[ \t]+/, "", s); sub(/[ \t]+$/, "", s); return s }
    function text(s, i) { s = $1; for (i = 2; i <= NF; i++) s = s " " $i; return s }
    # `//` opens a comment outside a quoted path alone, so stripping it blind
    # truncates a path at its own double slash and quotes back at its author a
    # path the file does not declare.
    function decomment(s, i, q, c) {
      for (i = 1; i <= length(s); i++) {
        c = substr(s, i, 1)
        if (c == "\"") q = !q
        else if (!q && c == "/" && substr(s, i + 1, 1) == "/") return substr(s, 1, i - 1)
      }
      return s
    }
    # The token go reads as the path out of <rest>, the text after the keyword;
    # DETAIL carries the path on "ok" and what the sentence quotes otherwise. A
    # quoted path may hold whitespace, so the quotes decide where it ends and
    # the fields do not.
    function pathof(rest, i, tail) {
      if (rest !~ /^"/) {
        if (rest ~ /[ \t]/) return "extra"
        DETAIL = rest
        return DETAIL ~ /[()]/ ? "parenpath" : "ok"
      }
      i = index(substr(rest, 2), "\"")
      if (i == 0) { DETAIL = rest; return "unclosedquote" }
      DETAIL = substr(rest, 2, i - 1)
      tail = trim(substr(rest, i + 2))
      if (tail != "") return "extra"
      if (DETAIL ~ /[ \t]/) return "quotedspace"
      return DETAIL ~ /[()]/ ? "parenpath" : "ok"
    }
    function refuse(s, d) { printf "%s\t%s\n", s, d; answered = 1; exit }
    # A line inside a block is held rather than refused: go reads an unclosed
    # block as the syntax error and reports that instead of the line.
    function hold(s, d) { if (held == "") { held = s; helddetail = d } }
    { sub(/\r$/, ""); $0 = decomment($0) }
    NF == 0 { next }
    # A `module` line carrying no path is one shape when the next line opens the
    # block the author meant to open on it, another when it does not, and the
    # edit differs: the lookahead is what tells them apart.
    pending { refuse(trim($0) ~ /^\(/ ? "parennext" : "bare", "") }
    inblock {
      if ($1 == ")") { inblock = 0; next }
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
      if (rest == "(") { inblock = 1; next }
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
      printf "carries no module directive. Add a 'module <path>' line naming the import path of this module, then re-release."
      ;;
    bare)
      printf "writes a bare 'module' directive with no path on the line, which go rejects with 'usage: module module/path'. Write 'module <path>' naming the import path of this module, then re-release."
      ;;
    parennext)
      printf "writes a bare 'module' directive and opens its factored block on the line below, which go rejects with 'usage: module module/path': the '(' has to be the last token of the module line itself. Write 'module (' and keep the path on its own line inside the block, then re-release."
      ;;
    extra)
      printf "writes the module directive '%s', which go rejects with 'usage: module module/path': the directive takes the module path alone and nothing else on the line. Write 'module <path>', then re-release." "$detail"
      ;;
    blockline)
      printf "writes the line '%s' inside its factored 'module (' block, where go reads every line as a module path and rejects this one with 'usage: module module/path'. Close the block above that line, or move the line out of the block, then re-release." "$detail"
      ;;
    quotedspace)
      printf "declares the quoted module path '%s', which carries whitespace: go reads the quoted path as written and Go tooling then refuses it as a malformed module path ('invalid char'), so nothing can fetch this module. Write the path without whitespace, then re-release." "$detail"
      ;;
    unclosedquote)
      printf "opens a quoted module path it never closes, as '%s', which go rejects as 'unexpected newline in string'. Close the quote on the same line, then re-release." "$detail"
      ;;
    parenline)
      printf "wraps its module path in parentheses on the module line, as '%s', which go rejects with 'usage: module module/path'. Write 'module <path>' with no parentheses, or leave the '(' as the last token on the line and put the path on its own line inside the block, then re-release." "$detail"
      ;;
    parenpath)
      printf "declares the module path '%s', which carries a parenthesis: no module path holds one, so go rejects the file with 'usage: module module/path'. Write the path without it, then re-release." "$detail"
      ;;
    blocknopath)
      printf "opens a factored 'module (' block that declares no path before it closes, so it declares no module path at all. Write the path on its own line inside the block, or replace the block with a single 'module <path>' line, then re-release."
      ;;
    unterminated)
      printf "opens a factored 'module (' block it never closes, which go rejects as a syntax error. Close the block with ')' on its own line, then re-release."
      ;;
    repeated)
      printf "declares more than one module path, which go rejects as a repeated module statement. Keep the one path this module is imported by, delete the rest, then re-release."
      ;;
    *)
      printf "carries a module directive the parser refused as '%s' and named no repair for, which is a defect in scripts/go-module-path.sh." "$shape"
      ;;
  esac
  return 1
}

# module_major_refusal <go.mod path> <module path> <major> <version>: the one
# sentence for the one condition, a version whose major the module path cannot
# carry. The fix moves every internal import of that module too, which is why
# it is named here. The last clause is a property of conventional commits: one
# breaking marker raises every version the range numbers, its own scope
# included or not, so a reader whose lane did not break can tell from the
# commit's subject that the move is not theirs to make.
module_major_refusal() {
  printf "%s module path '%s' must end in /v%s to release %s (Go semantic import versioning). Add the /v%s suffix to the module directive and rewrite internal imports, then re-release. A breaking marker on a commit whose conventional-commit scope names another module raises this version too, and where that is the subject in the range, this module's own API may be unchanged and the path move is not the fix." \
    "$1" "$2" "$3" "$4" "$3"
}

# verify_module_path <go.mod path> <expected path without /vN> <version> <major>:
# status 0 when the module path can publish <version>, 1 with an error
# annotation when it cannot. <major> is the version's major as the caller read
# it, possibly empty or non-numeric. Both halves of the rule are asserted
# because both are invisible until a consumer runs `go get` and neither is
# fixable afterwards, a published module version being immutable: the base-path
# half holds at EVERY version, since a path naming another repository is
# unfetchable whatever the major says, which is why there is no early exit.
verify_module_path() {
  local file="$1" base="$2" version="$3" major="$4" modpath expected="$2"
  # On a refusal the parser's stdout is why it read no path, so the annotation
  # names the shape the file carries and the edit that repairs it.
  if ! modpath="$(go_module_path <"$file")"; then
    gha_annotate error '%s cannot release %s: it %s' "${file}" "${version}" "${modpath}"
    return 1
  fi
  case "$major" in
    '' | *[!0-9]*)
      gha_annotate notice "'%s' has no numeric major, so only the base-path rule applies" "${version}"
      ;;
    *)
      if [ "$major" -ge 2 ]; then
        expected="${base}/v${major}"
        # A path that names this module but carries the wrong major suffix is
        # the semantic-import-versioning mistake, and it has its own sentence.
        case "$modpath" in
          "$expected") : ;;
          "$base" | "$base"/v[0-9]*)
            gha_annotate error '%s' "$(module_major_refusal "$file" "$modpath" "$major" "$version")"
            return 1
            ;;
        esac
      fi
      ;;
  esac
  if [ "$modpath" != "$expected" ]; then
    gha_annotate error "%s module path '%s' must be '%s' to release %s. A module path must name its own repository or Go tooling cannot fetch it. Fix the module directive (and internal imports for a /vN major), then re-release." \
      "${file}" "${modpath}" "${expected}" "${version}"
    return 1
  fi
  printf "ok: %s module path '%s' matches '%s' (%s)\n" "$file" "$modpath" "$expected" "$version"
}
