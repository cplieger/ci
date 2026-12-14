// Command copy-of-check reads NUL-separated paths of Go and TypeScript files
// on stdin, relative to the working directory, which is the repository's
// root, checks every copy-of marker in them against its source, and prints
// "<path>\t<line>\t<refusal>; <fix>" for each marker it refuses, sorted by
// path and line. It exits 1 when it refused a marker, and 2 when it cannot
// run the check. A ruled: or held: citation names a document in the same
// checkout.
package main

import (
	"bufio"
	"bytes"
	"cmp"
	"errors"
	"flag"
	"fmt"
	"io"
	"net/http"
	"os"
	"path"
	"slices"
	"strconv"
	"strings"
	"syscall"
	"time"
	"unicode"

	"golang.org/x/mod/semver"
)

type config struct {
	typescript  string
	npmRegistry string
}

func main() {
	var cfg config
	flag.StringVar(&cfg.typescript, "typescript", "", "the `directory` of the @typescript/typescript6 package that reads TypeScript files")
	flag.StringVar(&cfg.npmRegistry, "npm-registry", "https://registry.npmjs.org", "the npm registry `URL` TypeScript sources are fetched from")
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

// language is what the check needs to know about a copy's language.
type language struct {
	symbol      func(name string) bool
	checkSource func(pkg, version string) error
	parse       func(c *checker, p string, data []byte) (*unit, error)
	// remote fetches pkg at version and finds file, or symbol in file or in
	// the package's entry when file is empty.
	remote func(c *checker, lang *language, pkg, version, file, symbol string) (fetched, error)
	// pin returns the versions the lockfile or go.mod nearest copyPath pins
	// pkg at, with that file's path, or why it cannot be read.
	pin func(c *checker, copyPath, pkg string) (pins []string, lock, why string)
	// semver returns a version in golang.org/x/mod/semver's form.
	semver func(version string) string
	name   string
	exts   []string
	roots  []string
	scoped bool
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
	goMods   map[string]goModule
	npmPkgs  map[string]npmResult
	docs     map[string]ruledDoc
	ts       *tsProc
	http     *http.Client
	cfg      config
	refusals []refusal
}

func run(in io.Reader, out io.Writer, cfg config) (found bool, err error) {
	data, err := io.ReadAll(in)
	if err != nil {
		return false, err
	}
	c := &checker{
		units: map[string]*unit{}, goMods: map[string]goModule{}, npmPkgs: map[string]npmResult{},
		docs: map[string]ruledDoc{}, http: &http.Client{Timeout: 2 * time.Minute}, cfg: cfg,
	}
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
	u, err := c.load(lang, p)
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
	switch {
	case m.consts && m.holds(heldKey):
		c.refuse(p, m.line, "consts compares only the constants of a copy the user ruled, and held: compares the whole copy at its version; drop consts")
		return nil
	case m.consts && !m.holds(ruledKey):
		c.refuse(p, m.line, "consts compares only the constants of a copy the user ruled, and this marker cites no ruling; "+
			`add ruled: <doc> "<section>", or drop consts to compare the file whole`)
		return nil
	}
	if m.cite != nil {
		why, err := c.ruling(p, m.cite)
		if err != nil || why != "" {
			if why != "" {
				c.refuse(p, m.line, "%s", why)
			}
			return err
		}
	}
	src, err := c.source(p, lang, m)
	if err != nil {
		return err
	}
	if src.why != "" {
		c.refuse(p, m.line, "%s", src.why)
		return nil
	}
	if mk, ok := src.u.chain(src.name); ok {
		c.refuse(p, m.line, "the source %s itself carries a copy-of marker (%s:%d); point this marker at that marker's source", src.label, src.u.path, mk.line)
		return nil
	}
	var why string
	switch {
	case m.consts:
		why = compareConsts(cp, src.u, src.label)
	case m.symbol == "":
		why = compareUnits(cp, src.u, src.label)
	default:
		why = compareDecl(cp.decls[m.symbol], src.u.decls[src.name], src.label)
	}
	if why != "" {
		c.refuse(p, m.line, "%s", why)
	}
	return nil
}

// found is a marker's source: the unit holding it, the name of the
// declaration a symbol marker compares with, the label refusals call the
// source by, or why it cannot be found.
type found struct {
	u                *unit
	name, label, why string
}

// fetched is a remote source, or why it cannot be found; gone says the
// module or package exists at that version but the file or symbol does not.
type fetched struct {
	u         *unit
	name, why string
	gone      bool
}

// source finds the source a marker names; err is a failure of the check
// itself.
func (c *checker) source(copyPath string, lang *language, m *marker) (found, error) {
	label := m.src.String()
	if m.src.pkg != "" {
		return c.remoteSource(copyPath, lang, m)
	}
	root, _, ok := moduleRoot(copyPath, lang.roots)
	if !ok {
		return found{why: fmt.Sprintf("no %s holds %s, so the same-module source %s has no module root; name the source as <module>@<version>/<file>",
			strings.Join(lang.roots, " or "), copyPath, label)}, nil
	}
	p := path.Join(root, m.src.file)
	u, err := c.load(lang, p)
	_, setup := errors.AsType[*setupError](err)
	switch {
	case setup:
		return found{}, err
	case notExist(err):
		return found{why: fmt.Sprintf("the source %s does not exist at %s; fix the path, which is relative to the module root", label, p)}, nil
	case err != nil:
		return found{why: unreadable(label, p, lang, err)}, nil
	}
	if m.symbol != "" {
		if _, ok := u.decls[m.symbol]; !ok {
			return found{why: fmt.Sprintf("the source %s declares no %s; fix the symbol or the source", label, m.symbol)}, nil
		}
	}
	return found{u: u, name: m.symbol, label: label}, nil
}

// remoteSource applies the pin rule, then fetches the source at the marker's
// version: while the repo pins the source's module or package and the source
// still exists at the pin, the marker must name the pin; once the source is
// gone there, the marker's version is the fork point. A held: marker sits
// below every pin instead.
func (c *checker) remoteSource(copyPath string, lang *language, m *marker) (found, error) {
	label := m.src.String()
	pins, lock, why := lang.pin(c, copyPath, m.src.pkg)
	if why != "" {
		return found{why: why}, nil
	}
	below := len(pins) > 0 && !slices.ContainsFunc(pins, func(v string) bool {
		return semver.Compare(lang.semver(m.src.version), lang.semver(v)) >= 0
	})
	switch {
	case m.holds(heldKey) && len(pins) == 0:
		return found{why: heldUnpinned(m, lock)}, nil
	case m.holds(heldKey) && !below:
		return found{why: fmt.Sprintf("%s pins %s at %s, and held: keeps a copy below the pin, which %s is not; drop held:, and the pin rule then says whether the version must move",
			lock, m.src.pkg, strings.Join(pins, ", "), m.src.version)}, nil
	case !m.holds(heldKey) && len(pins) > 0 && !slices.Contains(pins, m.src.version):
		why, err := c.pinRefusal(lang, m, pins, lock)
		if err != nil || why != "" {
			return found{why: why}, err
		}
	}
	at, err := lang.remote(c, lang, m.src.pkg, m.src.version, m.src.file, m.symbol)
	if err != nil || at.why != "" {
		return found{why: at.why}, err
	}
	return found{u: at.u, name: at.name, label: label}, nil
}

// heldUnpinned says why a held: marker whose source nothing pins is refused.
func heldUnpinned(m *marker, lock string) string {
	nothing := "nothing pins " + m.src.pkg
	if lock != "" {
		nothing = lock + " does not pin " + m.src.pkg
	}
	return fmt.Sprintf("%s, so %s is already a fork point that stays fixed, and held: keeps a copy only below a pin; drop held:", nothing, m.src.version)
}

// pinRefusal says why m must name one of pins instead of its version: the
// source still exists there.
func (c *checker) pinRefusal(lang *language, m *marker, pins []string, lock string) (string, error) {
	for _, v := range pins {
		at, err := lang.remote(c, lang, m.src.pkg, v, m.src.file, m.symbol)
		switch {
		case err != nil:
			return "", err
		case at.gone:
			continue
		case at.why != "":
			return at.why, nil
		}
		what := source{pkg: m.src.pkg, version: v, file: m.src.file}.String()
		if m.symbol != "" {
			what += " " + m.symbol
		}
		return fmt.Sprintf("%s pins %s at %s, where the source %s still exists, but the marker names %s; set the marker's version to %s, so a bump re-checks the copy",
			lock, m.src.pkg, v, what, m.src.version, v), nil
	}
	return "", nil
}

// load reads and parses the repository file p once per run.
func (c *checker) load(lang *language, p string) (*unit, error) {
	if u, ok := c.units[p]; ok {
		return u, nil
	}
	data, err := os.ReadFile(p)
	if err != nil {
		return nil, err
	}
	return c.parse(lang, p, p, data)
}

// parseRemote parses data as the module or package file named name once
// per run. Its key starts with a NUL, which no repository path holds, since
// a repository can hold a file at a path such as example.com/lib@v1.0.0/a.go.
func (c *checker) parseRemote(lang *language, name string, data []byte) (*unit, error) {
	return c.parse(lang, "\x00"+name, name, data)
}

func (c *checker) parse(lang *language, key, name string, data []byte) (*unit, error) {
	if u, ok := c.units[key]; ok {
		return u, nil
	}
	u, err := lang.parse(c, name, data)
	if err != nil {
		return nil, err
	}
	c.units[key] = u
	return u, nil
}

// notExist reports a path that names no file. A path running through a
// file, such as go.mod/x.go, fails with ENOTDIR, which os.IsNotExist does
// not match.
func notExist(err error) bool {
	return os.IsNotExist(err) || errors.Is(err, syscall.ENOTDIR)
}

// unreadable says why the source file p, which exists, cannot be compared.
func unreadable(label, p string, lang *language, err error) string {
	if line, msg, ok := syntaxError(err); ok {
		return fmt.Sprintf("the source %s does not parse as %s (%s:%d: %s); fix the source or the marker", label, lang.name, p, line, msg)
	}
	return fmt.Sprintf("the source %s cannot be read (%v); fix the path", label, err)
}

// moduleRoot returns the nearest directory at or above p's that holds one of
// names, and the first of names it holds, stopping at the working directory.
func moduleRoot(p string, names []string) (dir, name string, ok bool) {
	for dir = path.Dir(p); ; dir = path.Dir(dir) {
		if i := slices.IndexFunc(names, func(name string) bool { return regular(path.Join(dir, name)) }); i >= 0 {
			return dir, names[i], true
		}
		if dir == "." {
			return "", "", false
		}
	}
}

func regular(p string) bool {
	st, err := os.Stat(p)
	return err == nil && st.Mode().IsRegular()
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
