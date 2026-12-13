package main

import (
	"fmt"
	"path"
	"regexp"
	"strings"
)

// markerPrefix matches a comment's text from its "//"; copy-of-files.sh greps
// the same shape at a line start, so the two must change together.
var markerPrefix = regexp.MustCompile(`^//[ \t]*copy-of:`)

const grammar = `write "copy-of: <source> [<symbol>] [consts] [ruled: <repo>/<doc> \"<section>\"]"`

var repoName = regexp.MustCompile(`^[A-Za-z0-9._-]+$`)

// source is a marker's source: a same-module path when pkg is empty,
// otherwise a module or package at a version, with file naming one of its files.
type source struct {
	pkg, version, file string
}

func (s source) String() string {
	switch {
	case s.pkg == "":
		return s.file
	case s.file == "":
		return s.pkg + "@" + s.version
	}
	return s.pkg + "@" + s.version + "/" + s.file
}

type citation struct {
	repo, doc, section string
}

type marker struct {
	ruled  *citation
	src    source
	symbol string
	line   int
	consts bool
}

// parseMarker parses a marker comment's text, returning why it does not
// parse when it does not.
func parseMarker(text string, lang *language) (m marker, why string) {
	head, tail, ruled := cutRuled(strings.TrimSpace(markerPrefix.ReplaceAllString(text, "")))
	fields := strings.Fields(head)
	if len(fields) == 0 {
		return m, "it names no source"
	}
	if m.src, why = parseSource(fields[0], lang); why != "" {
		return m, why
	}
	rest := fields[1:]
	if len(rest) > 0 && rest[0] != "consts" {
		m.symbol, rest = rest[0], rest[1:]
		if !lang.symbol(m.symbol) {
			return m, fmt.Sprintf("%q is not a %s declaration name", m.symbol, lang.name)
		}
	}
	if len(rest) > 0 && rest[0] == "consts" {
		m.consts, rest = true, rest[1:]
	}
	if why := formWhy(&m, rest); why != "" {
		return m, why
	}
	if ruled {
		c, why := parseCitation(tail)
		if why != "" {
			return m, why
		}
		m.ruled = &c
	}
	return m, ""
}

// formWhy says why a marker's words after its source make no form.
func formWhy(m *marker, rest []string) string {
	switch {
	case len(rest) > 0:
		return fmt.Sprintf("%q is not part of a marker", rest[0])
	case m.symbol != "" && m.consts:
		return "consts compares a whole file's constants, so it takes no symbol"
	case m.src.pkg != "" && m.src.file == "" && m.symbol == "":
		return fmt.Sprintf("%s names neither a file (%s/<file>) nor a symbol", m.src, m.src)
	}
	return ""
}

// cutRuled splits text at its "ruled:" word.
func cutRuled(text string) (head, tail string, found bool) {
	for i := 0; ; {
		j := strings.Index(text[i:], "ruled:")
		if j < 0 {
			return text, "", false
		}
		k := i + j
		if k == 0 || text[k-1] == ' ' || text[k-1] == '\t' {
			return text[:k], text[k+len("ruled:"):], true
		}
		i = k + 1
	}
}

func parseSource(s string, lang *language) (src source, why string) {
	at := strings.Index(s, "@")
	if lang.scoped && strings.HasPrefix(s, "@") {
		if at = strings.Index(s[1:], "@"); at >= 0 {
			at++
		}
	}
	if at < 0 {
		if why := checkFile(s, lang, "the source path"); why != "" {
			return source{}, why
		}
		return source{file: s}, ""
	}
	pkg, rest := s[:at], s[at+1:]
	version, file, _ := strings.Cut(rest, "/")
	if err := lang.checkSource(pkg, version); err != nil {
		return source{}, err.Error()
	}
	if file != "" {
		if why := checkFile(file, lang, "the file "+pkg+"@"+version+" names"); why != "" {
			return source{}, why
		}
	}
	return source{pkg: pkg, version: version, file: file}, ""
}

func checkFile(p string, lang *language, what string) string {
	if !localSlash(p) {
		return fmt.Sprintf("%s %q is absolute or leaves its root; write it relative to the module root", what, p)
	}
	if !lang.hasExt(p) {
		return fmt.Sprintf("%s %q is not a %s file", what, p, lang.name)
	}
	return ""
}

func parseCitation(tail string) (c citation, why string) {
	const want = `write ruled: <repo>/<doc> "<section>"`
	tail = strings.TrimSpace(tail)
	ref, sec, _ := strings.Cut(tail, " ")
	repo, doc, _ := strings.Cut(ref, "/")
	sec = strings.TrimSpace(sec)
	switch {
	case !repoName.MatchString(repo) || repo == "." || repo == "..":
		return citation{}, fmt.Sprintf("ruled: cites %q, which names no repository; %s", ref, want)
	case !localSlash(doc):
		return citation{}, fmt.Sprintf("ruled: cites %q, which names no document in %s; %s", ref, repo, want)
	case len(sec) < 2 || sec[0] != '"' || sec[len(sec)-1] != '"' ||
		strings.Contains(sec[1:len(sec)-1], `"`) || strings.TrimSpace(sec[1:len(sec)-1]) == "":
		return citation{}, fmt.Sprintf("ruled: names its section as %q, not one quoted heading; %s", sec, want)
	}
	return citation{repo: repo, doc: doc, section: strings.TrimSpace(sec[1 : len(sec)-1])}, ""
}

// localSlash reports whether p is a clean, relative slash path inside its root.
func localSlash(p string) bool {
	return p != "" && p != "." && path.Clean(p) == p && !path.IsAbs(p) &&
		p != ".." && !strings.HasPrefix(p, "../") && !strings.Contains(p, `\`)
}
