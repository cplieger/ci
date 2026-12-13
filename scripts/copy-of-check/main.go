// Command copy-of-check reads NUL-separated paths of Go and TypeScript files
// on stdin, relative to the working directory, which is the repository's
// root, checks every copy-of marker in them against its source, and prints
// "<path>\t<line>\t<refusal>; <fix>" for each marker it refuses, sorted by
// path and line. It exits 1 when it refused a marker, and 2 when it cannot
// run the check.
package main

import (
	"bufio"
	"bytes"
	"cmp"
	"fmt"
	"io"
	"os"
	"path"
	"slices"
	"strconv"
	"unicode"
)

func main() {
	found, err := run(os.Stdin, os.Stdout)
	if err != nil {
		fmt.Fprintln(os.Stderr, "copy-of-check:", err)
		os.Exit(2)
	}
	if found {
		os.Exit(1)
	}
}

// language is what the marker grammar needs to know about a copy's language.
type language struct {
	symbol      func(name string) bool
	checkSource func(pkg, version string) error
	name        string
	exts        []string
	scoped      bool
}

func (l *language) hasExt(p string) bool { return slices.Contains(l.exts, path.Ext(p)) }

type refusal struct {
	path string
	msg  string
	line int
}

type checker struct {
	units    map[string]*unit
	refusals []refusal
}

func run(in io.Reader, out io.Writer) (bool, error) {
	data, err := io.ReadAll(in)
	if err != nil {
		return false, err
	}
	c := &checker{units: map[string]*unit{}}
	for p := range bytes.SplitSeq(data, []byte{0}) {
		if len(p) == 0 {
			continue
		}
		if err := c.checkFile(string(p)); err != nil {
			return false, err
		}
	}
	return len(c.refusals) > 0, c.write(out)
}

func (c *checker) refuse(p string, line int, format string, args ...any) {
	c.refusals = append(c.refusals, refusal{path: p, line: line, msg: fmt.Sprintf(format, args...)})
}

func (c *checker) write(out io.Writer) error {
	slices.SortStableFunc(c.refusals, func(a, b refusal) int {
		return cmp.Or(cmp.Compare(a.path, b.path), cmp.Compare(a.line, b.line))
	})
	w := bufio.NewWriter(out)
	for _, r := range c.refusals {
		fmt.Fprintf(w, "%s\t%d\t%s\n", printable(r.path), r.line, printable(r.msg))
	}
	return w.Flush()
}

func (c *checker) checkFile(p string) error {
	if !goLang.hasExt(p) {
		return fmt.Errorf("%s is not a Go or TypeScript file", printable(p))
	}
	u, err := c.loadGo(p)
	if err != nil {
		line, why, ok := syntaxError(err)
		if !ok {
			return err
		}
		c.refuse(p, line, "%s does not parse as Go (%s); fix its syntax", p, why)
		return nil
	}
	whole := 0
	for _, raw := range u.markers {
		m, why := parseMarker(raw.text, goLang)
		if why == "" {
			why = placement(raw, &m, &whole)
		}
		if why != "" {
			c.refuse(p, raw.line, "copy-of marker does not parse: %s; %s", why, grammar)
			continue
		}
		m.line = raw.line
		c.checkMarker(p, u, &m)
	}
	return nil
}

// placement says why a parsed marker sits where its form does not belong;
// whole holds the line of the file's whole-file marker once one is seen.
func placement(raw rawMarker, m *marker, whole *int) string {
	switch {
	case m.symbol == "" && !raw.header:
		return "a marker naming no symbol compares the whole file, so it sits before the package clause or first statement"
	case m.symbol == "" && *whole != 0:
		return fmt.Sprintf("the file already has a whole-file marker on line %d; keep one", *whole)
	case m.symbol == "":
		*whole = raw.line
		return ""
	case raw.header:
		return fmt.Sprintf("a marker naming %s sits in the comment block directly above %s, not before the code", m.symbol, m.symbol)
	case raw.names == nil:
		return fmt.Sprintf("the marker for %s sits in no declaration's comment block; move it directly above %s", m.symbol, m.symbol)
	case !slices.Contains(raw.names, m.symbol):
		return fmt.Sprintf("the marker for %s sits above %s; move it directly above %s", m.symbol, raw.names[0], m.symbol)
	}
	return ""
}

func (c *checker) checkMarker(p string, cp *unit, m *marker) {
	src, label, why := c.source(p, m)
	if why != "" {
		c.refuse(p, m.line, "%s", why)
		return
	}
	if mk, ok := src.chain(m.symbol); ok {
		c.refuse(p, m.line, "the source %s itself carries a copy-of marker (%s:%d); point this marker at that marker's source", label, src.path, mk.line)
		return
	}
	if m.symbol == "" {
		why = compareUnits(cp, src, label)
	} else {
		sd, ok := src.lookup(m.symbol)
		if !ok {
			c.refuse(p, m.line, "the source %s declares no %s; fix the symbol or the source", label, m.symbol)
			return
		}
		cd, _ := cp.lookup(m.symbol)
		why = compareDecl(cd, sd, label)
	}
	if why != "" {
		c.refuse(p, m.line, "%s", why)
	}
}

// source loads the unit a marker names, with the label refusals call it by,
// or says why it cannot.
func (c *checker) source(copyPath string, m *marker) (src *unit, label, why string) {
	label = m.src.String()
	if m.src.pkg != "" {
		return nil, label, fmt.Sprintf("the source %s is in another module, which this check does not fetch yet; name a same-module path", label)
	}
	root, ok := moduleRoot(copyPath, "go.mod")
	if !ok {
		return nil, label, fmt.Sprintf("no go.mod holds %s, so the same-module source %s has no module root; name the source as <module>@<version>/<file>", copyPath, label)
	}
	p := path.Join(root, m.src.file)
	u, err := c.loadGo(p)
	switch {
	case err == nil:
		return u, label, ""
	case os.IsNotExist(err):
		return nil, label, fmt.Sprintf("the source %s does not exist at %s; fix the path, which is relative to the module root", label, p)
	}
	if line, msg, ok := syntaxError(err); ok {
		return nil, label, fmt.Sprintf("the source %s does not parse as Go (%s:%d: %s); fix the source or the marker", label, p, line, msg)
	}
	return nil, label, fmt.Sprintf("the source %s cannot be read (%v); fix the path", label, err)
}

// moduleRoot returns the nearest directory at or above p's that holds name,
// stopping at the working directory.
func moduleRoot(p, name string) (string, bool) {
	for dir := path.Dir(p); ; dir = path.Dir(dir) {
		if st, err := os.Stat(path.Join(dir, name)); err == nil && st.Mode().IsRegular() {
			return dir, true
		}
		if dir == "." {
			return "", false
		}
	}
}

// printable quotes a field holding a character a log would act on or hide,
// a tab or newline included, so each refusal stays one tab-separated line.
func printable(s string) string {
	for _, r := range s {
		if !unicode.IsPrint(r) {
			return strconv.Quote(s)
		}
	}
	return s
}
