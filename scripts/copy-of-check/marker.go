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

const grammar = `write "copy-of: <source> [<symbol>] [consts] [ruled: <doc> \"<section>\" | held: <doc> \"<section>\"]"`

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

// citation is a ruled: or held: citation, key naming which: doc is
// relative to the repository root.
type citation struct {
	key, doc, section string
}

// The citation keywords; a marker carries at most one.
const (
	ruledKey = "ruled:"
	heldKey  = "held:"
)

type marker struct {
	cite   *citation
	src    source
	symbol string
	line   int
	consts bool
}

// holds reports whether m cites under key.
func (m *marker) holds(key string) bool { return m.cite != nil && m.cite.key == key }

// parseMarker parses a marker comment's text, returning why it does not
// parse when it does not.
func parseMarker(text string, lang *language) (m marker, why string) {
	head, key, tail, why := cutCitation(strings.TrimSpace(markerPrefix.ReplaceAllString(text, "")))
	if why != "" {
		return m, why
	}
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
	if key != "" {
		var c citation
		if c, why = parseCitation(key, tail); why != "" {
			return m, why
		}
		m.cite = &c
	}
	why = formWhy(&m, rest)
	return m, why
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
	case m.holds(heldKey) && m.src.pkg == "":
		return fmt.Sprintf("held: keeps a copy below the pin of its source's module, and %s is in this module, which has no version; drop held:", m.src)
	}
	return ""
}

// citeWord matches a citation keyword starting a word; cutCitation reads it
// with quoted sections masked, so a heading may hold one.
var citeWord = regexp.MustCompile(`(?:^|[ \t])(` + ruledKey + `|` + heldKey + `)`)

// cutCitation splits text at its citation keyword, outside a quoted section;
// why says the text names two.
func cutCitation(text string) (head, key, tail, why string) {
	masked := []byte(text)
	quoted := false
	for i, b := range masked {
		if b == '"' {
			quoted = !quoted
		} else if quoted {
			masked[i] = '_'
		}
	}
	found := citeWord.FindAllSubmatchIndex(masked, 2)
	switch len(found) {
	case 0:
		return text, "", "", ""
	case 2:
		return "", "", "", fmt.Sprintf("it names %s after %s; a marker carries at most one of %s and %s",
			text[found[1][2]:found[1][3]], text[found[0][2]:found[0][3]], ruledKey, heldKey)
	}
	at, end := found[0][2], found[0][3]
	return text[:at], text[at:end], text[end:], ""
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

func parseCitation(key, tail string) (c citation, why string) {
	want := "write " + key + ` <doc> "<section>", the doc's path relative to the repository root`
	tail = strings.TrimSpace(tail)
	doc, sec := tail, ""
	if i := strings.IndexAny(tail, " \t"); i >= 0 {
		doc, sec = tail[:i], strings.TrimSpace(tail[i+1:])
	}
	switch {
	case !localSlash(doc) || strings.HasPrefix(doc, `"`):
		return citation{}, fmt.Sprintf("%s cites %q, which names no document in this repository; %s", key, doc, want)
	case len(sec) < 2 || sec[0] != '"' || sec[len(sec)-1] != '"' ||
		strings.Contains(sec[1:len(sec)-1], `"`) || strings.TrimSpace(sec[1:len(sec)-1]) == "":
		return citation{}, fmt.Sprintf("%s names its section as %q, not one quoted heading; %s", key, sec, want)
	}
	return citation{key: key, doc: doc, section: strings.TrimSpace(sec[1 : len(sec)-1])}, ""
}

// localSlash reports whether p is a clean, relative slash path inside its root.
func localSlash(p string) bool {
	return p != "" && p != "." && path.Clean(p) == p && !path.IsAbs(p) &&
		p != ".." && !strings.HasPrefix(p, "../") && !strings.Contains(p, `\`)
}
