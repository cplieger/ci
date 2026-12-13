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
	"errors"
	"flag"
	"fmt"
	"io"
	"os"
	"path"
	"slices"
	"strconv"
	"strings"
	"unicode"
)

type config struct {
	typescript string
}

func main() {
	var cfg config
	flag.StringVar(&cfg.typescript, "typescript", "", "the `directory` of the @typescript/typescript6 package that reads TypeScript files")
	flag.Parse()
	found, err := run(os.Stdin, os.Stdout, cfg)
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
	load        func(c *checker, p string) (*unit, error)
	name        string
	exts        []string
	roots       []string
	scoped      bool
}

func (l *language) hasExt(p string) bool { return slices.Contains(l.exts, path.Ext(p)) }

func languageOf(p string) (*language, bool) {
	for _, l := range []*language{goLang, tsLang} {
		if l.hasExt(p) {
			return l, true
		}
	}
	return nil, false
}

type refusal struct {
	path string
	msg  string
	line int
}

type checker struct {
	units    map[string]*unit
	ts       *tsProc
	cfg      config
	refusals []refusal
}

func run(in io.Reader, out io.Writer, cfg config) (found bool, err error) {
	data, err := io.ReadAll(in)
	if err != nil {
		return false, err
	}
	c := &checker{units: map[string]*unit{}, cfg: cfg}
	defer func() {
		if c.ts != nil {
			err = errors.Join(err, c.ts.close())
		}
	}()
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
	lang, ok := languageOf(p)
	if !ok {
		return fmt.Errorf("%s is not a Go or TypeScript file", printable(p))
	}
	u, err := lang.load(c, p)
	if err != nil {
		line, why, ok := syntaxError(err)
		if !ok {
			return err
		}
		c.refuse(p, line, "%s does not parse as %s (%s); fix its syntax", p, lang.name, why)
		return nil
	}
	whole := 0
	for _, raw := range u.markers {
		m, why := parseMarker(raw.text, lang)
		if why == "" {
			why = placement(raw, &m, &whole)
		}
		if why != "" {
			c.refuse(p, raw.line, "copy-of marker does not parse: %s; %s", why, grammar)
			continue
		}
		m.line = raw.line
		if err := c.checkMarker(p, lang, u, &m); err != nil {
			return err
		}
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
	case slices.Contains(raw.names, m.symbol):
		return ""
	case raw.names != nil:
		return fmt.Sprintf("the marker for %s sits above %s; move it directly above %s", m.symbol, raw.names[0], m.symbol)
	case raw.header:
		return fmt.Sprintf("a marker naming %s sits in the comment block directly above %s, not before the code", m.symbol, m.symbol)
	}
	return fmt.Sprintf("the marker for %s sits in no declaration's comment block; move it directly above %s", m.symbol, m.symbol)
}

// checkMarker refuses m when its copy differs from its source; an error is
// a failure of the check itself.
func (c *checker) checkMarker(p string, lang *language, cp *unit, m *marker) error {
	if m.consts && m.ruled == nil {
		c.refuse(p, m.line, "consts compares only the constants of a copy the user ruled, and this marker cites no ruling; "+
			`add ruled: <repo>/<doc> "<section>", or drop consts to compare the file whole`)
		return nil
	}
	src, label, why, err := c.source(p, lang, m)
	if err != nil {
		return err
	}
	if why != "" {
		c.refuse(p, m.line, "%s", why)
		return nil
	}
	if mk, ok := src.chain(m.symbol); ok {
		c.refuse(p, m.line, "the source %s itself carries a copy-of marker (%s:%d); point this marker at that marker's source", label, src.path, mk.line)
		return nil
	}
	switch {
	case m.consts:
		why = compareConsts(cp, src, label)
	case m.symbol == "":
		why = compareUnits(cp, src, label)
	default:
		sd, ok := src.lookup(m.symbol)
		if !ok {
			c.refuse(p, m.line, "the source %s declares no %s; fix the symbol or the source", label, m.symbol)
			return nil
		}
		cd, _ := cp.lookup(m.symbol)
		why = compareDecl(cd, sd, label)
	}
	if why != "" {
		c.refuse(p, m.line, "%s", why)
	}
	return nil
}

// source loads the unit a marker names, with the label refusals call it by,
// or says why it cannot; err is a failure of the check itself.
func (c *checker) source(copyPath string, lang *language, m *marker) (src *unit, label, why string, err error) {
	label = m.src.String()
	if m.src.pkg != "" {
		return nil, label, fmt.Sprintf("the source %s is in another module, which this check does not fetch yet; name a same-module path", label), nil
	}
	root, ok := moduleRoot(copyPath, lang.roots)
	if !ok {
		return nil, label, fmt.Sprintf("no %s holds %s, so the same-module source %s has no module root; name the source as <module>@<version>/<file>",
			strings.Join(lang.roots, " or "), copyPath, label), nil
	}
	p := path.Join(root, m.src.file)
	u, err := lang.load(c, p)
	_, setup := errors.AsType[*setupError](err)
	switch {
	case err == nil:
		return u, label, "", nil
	case setup:
		return nil, label, "", err
	case os.IsNotExist(err):
		return nil, label, fmt.Sprintf("the source %s does not exist at %s; fix the path, which is relative to the module root", label, p), nil
	}
	if line, msg, ok := syntaxError(err); ok {
		return nil, label, fmt.Sprintf("the source %s does not parse as %s (%s:%d: %s); fix the source or the marker", label, lang.name, p, line, msg), nil
	}
	return nil, label, fmt.Sprintf("the source %s cannot be read (%v); fix the path", label, err), nil
}

// moduleRoot returns the nearest directory at or above p's that holds one of
// names, stopping at the working directory.
func moduleRoot(p string, names []string) (string, bool) {
	for dir := path.Dir(p); ; dir = path.Dir(dir) {
		for _, name := range names {
			if st, err := os.Stat(path.Join(dir, name)); err == nil && st.Mode().IsRegular() {
				return dir, true
			}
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
