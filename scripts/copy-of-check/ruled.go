package main

import (
	"fmt"
	"os"
	"path"
	"strings"
)

// ruledDoc is a cited document's text, or why the citation cannot use it.
type ruledDoc struct {
	text, why string
}

// ruling says why the ruled: or held: citation of the copy at copyPath does
// not resolve: the section it cites must name copyPath or a directory
// holding it.
func (c *checker) ruling(copyPath string, ct *citation) (string, error) {
	doc, err := c.ruledDoc(ct)
	if err != nil || doc.why != "" {
		return doc.why, err
	}
	lines, ok := section(doc.text, ct.section)
	if !ok {
		return fmt.Sprintf("%s has no section %q, so %s was lifted or the citation is wrong; fix the citation, or share the code and delete the copy",
			ct.doc, ct.section, lifted(ct)), nil
	}
	covered := []string{copyPath}
	for d := path.Dir(copyPath); d != "." && d != "/"; d = path.Dir(d) {
		covered = append(covered, d+"/")
	}
	for _, l := range lines {
		for _, p := range covered {
			if namesPath(l, p) {
				return "", nil
			}
		}
	}
	return fmt.Sprintf("the section %q of %s names neither %s nor a directory holding it (written with a trailing /); name the copy there, or cite the section that does",
		ct.section, ct.doc, copyPath), nil
}

// noun names what a citation records: the user's ruling or an owner's hold.
func noun(ct *citation) string {
	if ct.key == heldKey {
		return "hold"
	}
	return "ruling"
}

// lifted names what a citation's missing document or section lifted.
func lifted(ct *citation) string {
	if ct.key == heldKey {
		return "the hold it recorded"
	}
	return "the ruling it held"
}

// ruledDoc reads the cited document from the checkout, once per run and
// keyword, since a refusal names the keyword.
func (c *checker) ruledDoc(ct *citation) (ruledDoc, error) {
	if d, ok := c.docs[ct.key+ct.doc]; ok {
		return d, nil
	}
	d, err := readDoc(ct)
	if err == nil {
		c.docs[ct.key+ct.doc] = d
	}
	return d, err
}

func readDoc(ct *citation) (ruledDoc, error) {
	doc, key := ct.doc, ct.key
	const fix = "the path is relative to the root of the copy's own repository"
	top, _, nested := strings.Cut(doc, "/")
	st, err := os.Stat(doc)
	missing := notExist(err)
	switch {
	case err == nil && !st.Mode().IsRegular():
		return ruledDoc{why: fmt.Sprintf("%s cites %s, which is not a file; cite the document that records the %s", key, doc, noun(ct))}, nil
	case missing && nested && !exists(top):
		return ruledDoc{why: fmt.Sprintf("%s cites %s, and this repository has no %s; %s, with no <repo>/ prefix", key, doc, top, fix)}, nil
	case missing:
		return ruledDoc{why: fmt.Sprintf("%s cites %s, which this repository does not hold, so %s was lifted or the citation is wrong; fix the citation (%s), or share the code and delete the copy", key, doc, lifted(ct), fix)}, nil
	case err != nil:
		return ruledDoc{}, err
	}
	text, err := os.ReadFile(doc)
	return ruledDoc{text: string(text)}, err
}

func exists(p string) bool {
	_, err := os.Lstat(p)
	return err == nil
}

// section returns the lines of every section of doc headed text, each
// running to the next heading of its level or a higher one, and whether
// doc has such a section. Only ATX headings outside fences count.
func section(doc, text string) (lines []string, found bool) {
	var f fenced
	level := 0
	for l := range strings.Lines(doc) {
		l = strings.TrimRight(l, "\r\n")
		if n, t, ok := heading(l); !f.step(l) && ok {
			switch {
			case t == text:
				level, found = n, true
				continue
			case n <= level:
				level = 0
			}
		}
		if level > 0 {
			lines = append(lines, l)
		}
	}
	return lines, found
}

// fenced tracks whether a Markdown line sits inside a fenced code block.
type fenced struct {
	ch byte
	n  int
}

// step reads line l and reports whether it is fenced: a fence line, or a
// line inside a fence.
func (f *fenced) step(l string) bool {
	ch, n, rest := fence(l)
	switch {
	case n == 0:
		return f.n > 0
	case f.n == 0 && (ch == '~' || !strings.Contains(rest, "`")):
		f.ch, f.n = ch, n
	case f.n > 0 && ch == f.ch && n >= f.n && strings.TrimSpace(rest) == "":
		f.n = 0
	}
	return true
}

// fence returns the character, length and rest of a fence line.
func fence(l string) (ch byte, n int, rest string) {
	s := strings.TrimLeft(l, " ")
	if len(l)-len(s) > 3 || s == "" || (s[0] != '`' && s[0] != '~') {
		return 0, 0, ""
	}
	n = len(s) - len(strings.TrimLeft(s, s[:1]))
	if n < 3 {
		return 0, 0, ""
	}
	return s[0], n, s[n:]
}

// heading returns an ATX heading's level and text without its closing #s.
func heading(l string) (level int, text string, ok bool) {
	s := strings.TrimLeft(l, " ")
	if len(l)-len(s) > 3 {
		return 0, "", false
	}
	n := len(s) - len(strings.TrimLeft(s, "#"))
	if n < 1 || n > 6 || (len(s) > n && s[n] != ' ' && s[n] != '\t') {
		return 0, "", false
	}
	t := strings.TrimSpace(s[n:])
	if u := strings.TrimRight(t, "#"); u == "" || strings.HasSuffix(u, " ") || strings.HasSuffix(u, "\t") {
		t = strings.TrimSpace(u)
	}
	return n, t, true
}

// namesPath reports whether l names p whole: no path character runs on
// before it or after it, a sentence's closing period aside.
func namesPath(l, p string) bool {
	for i := 0; ; {
		j := strings.Index(l[i:], p)
		if j < 0 {
			return false
		}
		k := i + j
		rest := l[k+len(p):]
		if (k == 0 || !pathChar(l[k-1])) &&
			(rest == "" || !pathChar(rest[0]) || rest[0] == '.' && (len(rest) == 1 || !pathChar(rest[1]))) {
			return true
		}
		i = k + 1
	}
}

func pathChar(b byte) bool {
	return 'a' <= b && b <= 'z' || 'A' <= b && b <= 'Z' || '0' <= b && b <= '9' || strings.IndexByte("._/-", b) >= 0
}
