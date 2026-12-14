package main

import (
	"bufio"
	"bytes"
	"context"
	_ "embed"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path"
	"regexp"
	"slices"
	"strings"

	"golang.org/x/mod/semver"
)

//go:embed ts-decls.mjs
var tsDecls []byte

var (
	jsIdent = regexp.MustCompile(`^[\p{L}\p{Nl}$_][\p{L}\p{Nl}\p{Mn}\p{Mc}\p{Nd}\p{Pc}$_]*$`)
	npmName = regexp.MustCompile(`^(@[a-z0-9~-][a-z0-9._~-]*/)?[a-z0-9~-][a-z0-9._~-]*$`)
)

var tsExts = []string{".ts", ".tsx", ".mts", ".cts"}

func isTS(p string) bool { return slices.Contains(tsExts, path.Ext(p)) }

var tsLang = &language{
	name:   "TypeScript",
	exts:   tsExts,
	roots:  []string{"package.json", "jsr.json"},
	scoped: true,
	symbol: jsIdent.MatchString,
	checkSource: func(pkg, version string) error {
		const fix = "; name an npm package and its exact version"
		if len(pkg) > 214 || !npmName.MatchString(pkg) {
			return fmt.Errorf("%q is not an npm package name%s", pkg, fix)
		}
		if semver.Canonical("v"+version) != "v"+version {
			return fmt.Errorf("%s@%s: %q is not an exact version%s", pkg, version, version, fix)
		}
		return nil
	},
	parse:  (*checker).parseTS,
	remote: (*checker).npmSource,
	pin:    npmPin,
	semver: func(v string) string { return "v" + v },
}

// setupError is a failure of the check itself, which exits 2 rather than
// refusing a marker.
type setupError struct{ error }

// parseError is a TypeScript file's first syntax error.
type parseError struct {
	msg  string
	line int
}

func (e *parseError) Error() string { return fmt.Sprintf("line %d: %s", e.line, e.msg) }

// tsProc is one node process running ts-decls.mjs, answering one JSON line
// per file it is sent.
type tsProc struct {
	cmd    *exec.Cmd
	in     io.WriteCloser
	out    *bufio.Reader
	stderr *capped
	script string
}

type tsFile struct {
	Error *struct {
		Msg  string `json:"msg"`
		Line int    `json:"line"`
	} `json:"error"`
	Markers []struct {
		Text   string   `json:"text"`
		Names  []string `json:"names"`
		Line   int      `json:"line"`
		Header bool     `json:"header"`
	} `json:"markers"`
	Decls []struct {
		Name    string `json:"name"`
		Toks    []tok  `json:"toks"`
		Line    int    `json:"line"`
		IsConst bool   `json:"isConst"`
	} `json:"decls"`
	Exports []reexport `json:"exports"`
}

// reexport is an export statement: From is "" for a local export, and Names
// pairs each exported name with the name it exports, or is nil for export *.
type reexport struct {
	From  string      `json:"from"`
	Names [][2]string `json:"names"`
}

func startTS(dir string) (*tsProc, error) {
	if dir == "" {
		return nil, errors.New("a TypeScript file is listed, so pass -typescript with the @typescript/typescript6 package directory")
	}
	node, err := exec.LookPath("node")
	if err != nil {
		return nil, fmt.Errorf("a TypeScript file is listed and node is not installed: %w", err)
	}
	f, err := os.CreateTemp("", "ts-decls-*.mjs")
	if err != nil {
		return nil, err
	}
	p := &tsProc{script: f.Name(), stderr: &capped{max: 64 << 10}}
	_, werr := f.Write(tsDecls)
	if werr = errors.Join(werr, f.Close()); werr != nil {
		return nil, errors.Join(werr, p.close())
	}
	// Closing stdin ends the process, so it needs no cancellation.
	cmd := exec.CommandContext(context.Background(), node, p.script, dir)
	cmd.Stderr = p.stderr
	in, err := cmd.StdinPipe()
	if err != nil {
		return nil, errors.Join(err, p.close())
	}
	out, err := cmd.StdoutPipe()
	if err != nil {
		return nil, errors.Join(err, p.close())
	}
	if err := cmd.Start(); err != nil {
		return nil, errors.Join(err, p.close())
	}
	p.cmd, p.in, p.out = cmd, in, bufio.NewReader(out)
	return p, nil
}

func (p *tsProc) describe(name string, text []byte) (*tsFile, error) {
	req, err := json.Marshal(struct {
		Path string `json:"path"`
		Text string `json:"text"`
	}{name, string(text)})
	if err != nil {
		return nil, err
	}
	if _, werr := p.in.Write(append(req, '\n')); werr != nil {
		return nil, p.failed(werr)
	}
	line, err := p.out.ReadBytes('\n')
	if err != nil {
		return nil, p.failed(err)
	}
	var f tsFile
	if err := json.Unmarshal(line, &f); err != nil {
		return nil, p.failed(err)
	}
	return &f, nil
}

// failed ends the process and reports err with what it wrote to stderr,
// which is complete only once Wait returns.
func (p *tsProc) failed(err error) error {
	if p.cmd != nil {
		err = errors.Join(err, p.in.Close(), p.cmd.Wait())
		p.cmd = nil
	}
	return fmt.Errorf("the TypeScript reader stopped (%w): %s", err, strings.TrimSpace(p.stderr.String()))
}

// close ends the process once it has answered every request, and removes
// its script.
func (p *tsProc) close() error {
	var err error
	if cmd := p.cmd; cmd != nil {
		p.cmd = nil
		if werr := errors.Join(p.in.Close(), cmd.Wait()); werr != nil {
			err = p.failed(werr)
		}
	}
	return errors.Join(err, os.Remove(p.script))
}

func (c *checker) parseTS(p string, data []byte) (*unit, error) {
	var err error
	if c.ts == nil {
		if c.ts, err = startTS(c.cfg.typescript); err != nil {
			return nil, &setupError{err}
		}
	}
	f, err := c.ts.describe(p, data)
	if err != nil {
		return nil, &setupError{err}
	}
	if f.Error != nil {
		return nil, &parseError{line: f.Error.Line, msg: f.Error.Msg}
	}
	u := &unit{path: p, decls: map[string]*decl{}, exports: f.Exports}
	for _, d := range f.Decls {
		u.add(d.Name, d.Line, d.IsConst, d.Toks)
	}
	for _, m := range f.Markers {
		if markerPrefix.MatchString(m.Text) {
			u.markers = append(u.markers, rawMarker{text: m.Text, line: m.Line, header: m.Header, names: m.Names})
		}
	}
	return u, nil
}

func (t *tok) UnmarshalJSON(b []byte) error {
	var v struct {
		Text string `json:"text"`
		Line int    `json:"line"`
	}
	if err := json.Unmarshal(b, &v); err != nil {
		return err
	}
	*t = tok{text: v.Text, line: v.Line}
	return nil
}

// capped keeps the first max bytes written to it and reports every write
// whole, since a short count would fail the command's Wait.
type capped struct {
	buf bytes.Buffer
	max int
}

func (w *capped) Write(b []byte) (int, error) {
	if room := w.max - w.buf.Len(); room > 0 {
		w.buf.Write(b[:min(len(b), room)])
	}
	return len(b), nil
}

func (w *capped) String() string { return w.buf.String() }
