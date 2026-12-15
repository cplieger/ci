package main

import (
	"bytes"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"testing"
)

// repo writes files under a fresh directory and makes it the working
// directory, as the job runs the checker from the repository's root.
func repo(t *testing.T, files map[string]string) {
	t.Helper()
	dir := t.TempDir()
	for p, s := range files {
		full := filepath.Join(dir, filepath.FromSlash(p))
		if err := os.MkdirAll(filepath.Dir(full), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(full, []byte(s), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	t.Chdir(dir)
}

// check runs the checker over paths and returns its refusal lines.
func check(t *testing.T, paths ...string) []string {
	t.Helper()
	return checkWith(t, testConfig, paths...)
}

func checkWith(t *testing.T, cfg config, paths ...string) []string {
	t.Helper()
	var out bytes.Buffer
	found, err := run(strings.NewReader(strings.Join(paths, "\x00")), &out, cfg)
	if err != nil {
		t.Fatalf("run: %v", err)
	}
	lines := strings.Split(strings.TrimSuffix(out.String(), "\n"), "\n")
	if out.Len() == 0 {
		lines = nil
	}
	if found != (len(lines) > 0) {
		t.Fatalf("found = %v with output %q", found, out.String())
	}
	return lines
}

func wantNone(t *testing.T, got []string) {
	t.Helper()
	if len(got) != 0 {
		t.Errorf("want no refusal, got:\n%s", strings.Join(got, "\n"))
	}
}

// wantOne asserts a single refusal at path and line whose text holds each part.
func wantOne(t *testing.T, got []string, path, line string, parts ...string) {
	t.Helper()
	if len(got) != 1 {
		t.Fatalf("want one refusal, got %d:\n%s", len(got), strings.Join(got, "\n"))
	}
	f := strings.Split(got[0], "\t")
	if len(f) != 3 || f[0] != path || f[1] != line {
		t.Fatalf("refusal %q is not at %s:%s", got[0], path, line)
	}
	for _, p := range parts {
		if !strings.Contains(f[2], p) {
			t.Errorf("refusal %q lacks %q", f[2], p)
		}
	}
}

const goMod = "module example.com/m\n\ngo 1.27\n"

const radarr = `package radarr

import "net/http"

// Option configures a Client.
type Option func(*options)

type options struct{ c *http.Client }

// WithHTTPClient sets the client.
func WithHTTPClient(c *http.Client) Option {
	return func(o *options) { o.c = c }
}

func (o *options) client() *http.Client {
	return o.c
}

const (
	retries = 3
	backoff = 2
)
`

// sonarr is radarr renamed, with different comments and layout, as arrapi's
// sonarr/options.go twins radarr/options.go.
const sonarr = `// copy-of: radarr/options.go

package sonarr

import (
	"net/http"
)

// Option configures a sonarr Client.
type Option func(*options)

type options struct {
	c *http.Client
}

func WithHTTPClient(c *http.Client) Option {
	return func(o *options) {
		o.c = c // keep it
	}
}

func (o *options) client() *http.Client { return o.c }

const (
	retries = 3
	backoff = 2
)
`

func TestWholeFileTwin(t *testing.T) {
	repo(t, map[string]string{"go.mod": goMod, "radarr/options.go": radarr, "sonarr/options.go": sonarr})
	wantNone(t, check(t, "sonarr/options.go"))
}

func TestOptionalPunctuation(t *testing.T) {
	src := "package a\n\nvar L = []int{1, 2}\n\nfunc G() { F(1, 2); return }\n"
	repo(t, map[string]string{"go.mod": goMod, "a.go": src})
	t.Run("equal", func(t *testing.T) {
		cp := "// copy-of: a.go\npackage b\n\nvar L = []int{\n\t1,\n\t2,\n}\n\nfunc G() {\n\tF(\n\t\t1,\n\t\t2,\n\t)\n\treturn\n}\n"
		if err := os.WriteFile("b.go", []byte(cp), 0o644); err != nil {
			t.Fatal(err)
		}
		wantNone(t, check(t, "b.go"))
	})
	t.Run("an element added", func(t *testing.T) {
		cp := "// copy-of: a.go\npackage b\n\nvar L = []int{1, 2, 3,}\n\nfunc G() { F(1, 2); return }\n"
		if err := os.WriteFile("b.go", []byte(cp), 0o644); err != nil {
			t.Fatal(err)
		}
		wantOne(t, check(t, "b.go"), "b.go", "1", `L differs from the source a.go: copy line 4 "," vs source line 3 "}"`)
	})
}

func TestWholeFileDiffers(t *testing.T) {
	cases := []struct {
		name, from, to, line string
		parts                []string
	}{
		{"token", "retries = 3", "retries = 4", "1", []string{`retries differs from the source radarr/options.go: copy line 25 "4" vs source line 20 "3"`}},
		{"added name", "\tbackoff = 2\n", "\tbackoff = 2\n\textra = 1\n", "1", []string{"the copy declares extra (line 27), which the source radarr/options.go does not"}},
		{"dropped name", "\tbackoff = 2\n", "", "1", []string{"the source radarr/options.go declares backoff (line 21), which the copy does not"}},
		{"shorter", "return o.c }", "return o.c; _ = 1 }", "1", []string{`options.client differs`, `copy line 22 ";" vs source line 17 "}"`}},
		{"longer source", "\to.c = c // keep it\n", "", "1", []string{`WithHTTPClient differs`, `copy line 18 "}" vs source line 12 "o"`}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if !strings.Contains(sonarr, tc.from) {
				t.Fatalf("fixture lacks %q", tc.from)
			}
			repo(t, map[string]string{
				"go.mod": goMod, "radarr/options.go": radarr,
				"sonarr/options.go": strings.Replace(sonarr, tc.from, tc.to, 1),
			})
			wantOne(t, check(t, "sonarr/options.go"), "sonarr/options.go", tc.line, tc.parts...)
		})
	}
}

// TestImplicitRepetition pins that a const spec with no values declares the
// values it repeats, and its place in the group when they use iota.
func TestImplicitRepetition(t *testing.T) {
	const src = "package a\n\nconst (\n\tA = iota + 1\n\tB\n\tC\n)\n\nconst (\n\tX uint8 = 1 << 2\n\tY\n)\n"
	cases := []struct {
		name, copy, line, part string
	}{
		{"whole file equal", "// copy-of: a/a.go\n" + strings.Replace(src, "package a", "package b", 1), "", ""},
		{
			"whole file reordered", "// copy-of: a/a.go\npackage b\n\nconst (\n\tA = iota + 1\n\tC\n\tB\n)\n\nconst (\n\tX uint8 = 1 << 2\n\tY\n)\n",
			"1", `C differs from the source a/a.go: copy line 6 "(iota 1)" vs source line 6 "(iota 2)"`,
		},
		{
			"repeated type differs", "// copy-of: a/a.go\npackage b\n\nconst (\n\tA = iota + 1\n\tB\n\tC\n)\n\nconst (\n\tX uint8 = 1 << 2\n\tY uint16\n)\n",
			"1", `Y differs from the source a/a.go: copy line 12 "uint16" vs source line 10 "uint8"`,
		},
		{
			"symbol on a repetition", "package b\n\nconst (\n\tA = iota\n\t// copy-of: a/a.go B\n\tB\n)\n",
			"5", `B differs from the source a/a.go: copy line 6 "(iota 1)" vs source line 4 "+"`,
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			repo(t, map[string]string{"go.mod": goMod, "a/a.go": src, "b/b.go": tc.copy})
			got := check(t, "b/b.go")
			if tc.part == "" {
				wantNone(t, got)
				return
			}
			wantOne(t, got, "b/b.go", tc.line, tc.part)
		})
	}
}

// TestBlankSpecs pins that blank declarations, such as an interface
// assertion, compare in source order under the name _.
func TestBlankSpecs(t *testing.T) {
	const src = "package a\n\nvar _ I = (*T)(nil)\n\ntype I interface{}\n\ntype T struct{}\n"
	cases := []struct {
		name, from, to, part string
	}{
		{"equal", "", "", ""},
		{"differs", "(*T)(nil)", "T{}", `_ differs from the source a/a.go: copy line 4 "T" vs source line 3 "("`},
		{"dropped", "var _ I = (*T)(nil)\n", "", "the source a/a.go declares _ (line 3), which the copy does not"},
		{"added", "type T struct{}\n", "type T struct{}\n\nvar _ = T{}\n", `_ differs from the source a/a.go: copy line 10 "var" vs source line 3 end of _`},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			cp := "// copy-of: a/a.go\n" + strings.Replace(strings.Replace(src, "package a", "package b", 1), tc.from, tc.to, 1)
			repo(t, map[string]string{"go.mod": goMod, "a/a.go": src, "b/b.go": cp})
			got := check(t, "b/b.go")
			if tc.part == "" {
				wantNone(t, got)
				return
			}
			wantOne(t, got, "b/b.go", "1", tc.part)
		})
	}
}

const symbolCopy = `package b

// copy-of: a/a.go WithHTTPClient
func WithHTTPClient(c *http.Client) Option {
	return func(o *options) { o.c = c }
}

// Kept for tests.
//
// copy-of: a/a.go options.client
func (o *options) client() *http.Client {
	return o.c
}

const (
	// copy-of: a/a.go backoff
	backoff = 2
	other   = 9
)

func own() {}
`

func TestSymbolMarker(t *testing.T) {
	t.Run("equal", func(t *testing.T) {
		repo(t, map[string]string{"go.mod": goMod, "a/a.go": radarr, "b/b.go": symbolCopy})
		wantNone(t, check(t, "b/b.go"))
	})
	t.Run("method differs", func(t *testing.T) {
		repo(t, map[string]string{
			"go.mod": goMod, "a/a.go": radarr,
			"b/b.go": strings.Replace(symbolCopy, "\treturn o.c\n", "\treturn nil\n", 1),
		})
		wantOne(t, check(t, "b/b.go"), "b/b.go", "10", `options.client differs from the source a/a.go: copy line 12 "nil" vs source line 16 "o"`)
	})
	t.Run("pointer receiver differs", func(t *testing.T) {
		repo(t, map[string]string{
			"go.mod": goMod, "a/a.go": radarr,
			"b/b.go": strings.Replace(symbolCopy, "func (o *options) client", "func (o options) client", 1),
		})
		wantOne(t, check(t, "b/b.go"), "b/b.go", "10", `copy line 11 "options" vs source line 15 "*"`)
	})
	t.Run("missing symbol", func(t *testing.T) {
		repo(t, map[string]string{"go.mod": goMod, "a/a.go": strings.Replace(radarr, "\tbackoff = 2\n", "", 1), "b/b.go": symbolCopy})
		wantOne(t, check(t, "b/b.go"), "b/b.go", "16", "the source a/a.go declares no backoff; fix the symbol or the source")
	})
}

func TestSourceRefusals(t *testing.T) {
	t.Run("missing file", func(t *testing.T) {
		repo(t, map[string]string{"go.mod": goMod, "sonarr/options.go": sonarr})
		wantOne(t, check(t, "sonarr/options.go"), "sonarr/options.go", "1",
			"the source radarr/options.go does not exist at radarr/options.go; fix the path, which is relative to the module root")
	})
	t.Run("path through a file", func(t *testing.T) {
		repo(t, map[string]string{"go.mod": goMod, "sonarr/options.go": strings.Replace(sonarr, "radarr/options.go", "go.mod/x.go", 1)})
		wantOne(t, check(t, "sonarr/options.go"), "sonarr/options.go", "1", "the source go.mod/x.go does not exist at go.mod/x.go")
	})
	t.Run("nested module root", func(t *testing.T) {
		repo(t, map[string]string{"go.mod": goMod, "sub/go.mod": goMod, "radarr/options.go": radarr, "sub/sonarr/options.go": sonarr})
		wantOne(t, check(t, "sub/sonarr/options.go"), "sub/sonarr/options.go", "1", "does not exist at sub/radarr/options.go")
	})
	t.Run("no module", func(t *testing.T) {
		repo(t, map[string]string{"radarr/options.go": radarr, "sonarr/options.go": sonarr})
		wantOne(t, check(t, "sonarr/options.go"), "sonarr/options.go", "1", "no go.mod holds sonarr/options.go")
	})
	t.Run("source does not parse", func(t *testing.T) {
		repo(t, map[string]string{"go.mod": goMod, "radarr/options.go": "package radarr\nfunc {\n", "sonarr/options.go": sonarr})
		wantOne(t, check(t, "sonarr/options.go"), "sonarr/options.go", "1", "the source radarr/options.go does not parse as Go (radarr/options.go:2:")
	})
	t.Run("copy does not parse", func(t *testing.T) {
		repo(t, map[string]string{"go.mod": goMod, "b.go": "// copy-of: a.go\npackage b\nfunc {\n"})
		wantOne(t, check(t, "b.go"), "b.go", "3", "b.go does not parse as Go")
	})
	t.Run("chained whole file", func(t *testing.T) {
		repo(t, map[string]string{
			"go.mod": goMod, "radarr/options.go": radarr, "sonarr/options.go": sonarr,
			"lidarr/options.go": strings.Replace(sonarr, "radarr/", "sonarr/", 1),
		})
		wantOne(t, check(t, "lidarr/options.go"), "lidarr/options.go", "1",
			"the source sonarr/options.go itself carries a copy-of marker (sonarr/options.go:1); point this marker at that marker's source")
	})
	t.Run("chained symbol", func(t *testing.T) {
		repo(t, map[string]string{
			"go.mod": goMod, "a/a.go": radarr, "b/b.go": symbolCopy,
			"c/c.go": "package c\n\n// copy-of: b/b.go options.client\nfunc (o *options) client() *http.Client {\n\treturn o.c\n}\n",
		})
		wantOne(t, check(t, "c/c.go"), "c/c.go", "3", "the source b/b.go itself carries a copy-of marker (b/b.go:10)")
	})
	t.Run("unmarked symbol of a marked file", func(t *testing.T) {
		repo(t, map[string]string{
			"go.mod": goMod, "a/a.go": radarr, "b/b.go": symbolCopy,
			"c/c.go": "package c\n\n// copy-of: b/b.go own\nfunc own() {}\n",
		})
		wantNone(t, check(t, "c/c.go"))
	})
}

func TestMarkerDoesNotParse(t *testing.T) {
	cases := []struct{ name, file, line, part string }{
		{"no source", "// copy-of:\npackage b\n", "1", "it names no source"},
		{"unknown word", "// copy-of: a.go consts extra\npackage b\n", "1", `"extra" is not part of a marker`},
		{"bad symbol", "// copy-of: a.go 1x\npackage b\n", "1", `"1x" is not a Go declaration name`},
		{"consts with symbol", "package b\n\n// copy-of: a.go F consts\nfunc F() {}\n", "3", "consts compares a whole file's constants, so it takes no symbol"},
		{"module without file or symbol", "// copy-of: example.com/x@v1.0.0\npackage b\n", "1", "example.com/x@v1.0.0 names neither a file"},
		{"noncanonical version", "// copy-of: example.com/x@v1.0/x.go\npackage b\n", "1", "name a module path and its canonical version"},
		{"bad module path", "// copy-of: Example..com@v1.0.0/x.go\npackage b\n", "1", "name a module path and its canonical version"},
		{"escaping path", "// copy-of: ../a.go\npackage b\n", "1", `the source path "../a.go" is absolute or leaves its root`},
		{"absolute path", "// copy-of: /a.go\npackage b\n", "1", `the source path "/a.go" is absolute or leaves its root`},
		{"unclean path", "// copy-of: x/../a.go\npackage b\n", "1", "is absolute or leaves its root"},
		{"escaping module file", "// copy-of: example.com/x@v1.0.0/../x.go\npackage b\n", "1", "is absolute or leaves its root"},
		{"other language", "// copy-of: a.ts\npackage b\n", "1", `the source path "a.ts" is not a Go file`},
		{"ruled without section", "// copy-of: a.go ruled: docs/rules.md\npackage b\n", "1", "not one quoted heading"},
		{"ruled unquoted", "// copy-of: a.go ruled: docs/rules.md Module rules\npackage b\n", "1", "not one quoted heading"},
		{"ruled empty section", "// copy-of: a.go ruled: docs/rules.md \" \"\npackage b\n", "1", "not one quoted heading"},
		{"ruled no doc", "// copy-of: a.go ruled: \"S\"\npackage b\n", "1", "names no document in this repository"},
		{"ruled absolute doc", "// copy-of: a.go ruled: /docs/rules.md \"S\"\npackage b\n", "1", "names no document in this repository"},
		{"ruled escaping doc", "// copy-of: a.go ruled: docs/../../x.md \"S\"\npackage b\n", "1", "names no document in this repository"},
		{"ruled and held", "// copy-of: example.com/x@v1.0.0/x.go ruled: docs/r.md \"S\" held: docs/h.md \"T\"\npackage b\n", "1", "it names held: after ruled:; a marker carries at most one of ruled: and held:"},
		{"held same module", "// copy-of: a.go held: docs/h.md \"S\"\npackage b\n", "1", "held: keeps a copy below the pin of its source's module, and a.go is in this module, which has no version; drop held:"},
		{"held without section", "// copy-of: example.com/x@v1.0.0/x.go held: docs/h.md\npackage b\n", "1", `held: names its section as "", not one quoted heading; write held: <doc> "<section>"`},
		{"whole file after code", "package b\n\n// copy-of: a.go\nfunc F() {}\n", "3", "a marker naming no symbol compares the whole file"},
		{"two whole-file markers", "// copy-of: a.go\n// copy-of: c.go\npackage b\n\nfunc F() {}\n", "2", "the file already has a whole-file marker on line 1"},
		{"symbol marker in header", "// copy-of: a.go F\npackage b\n\nfunc F() {}\n", "1", "sits in the comment block directly above F"},
		{"symbol marker detached", "package b\n\n// copy-of: a.go F\n\nfunc F() {}\n", "3", "sits in no declaration's comment block"},
		{"symbol marker in a body", "package b\n\nfunc F() {\n\t// copy-of: a.go F\n}\n", "4", "sits in no declaration's comment block"},
		{"symbol marker above another", "package b\n\n// copy-of: a.go F\nfunc G() {}\n\nfunc F() {}\n", "3", "the marker for F sits above G; move it directly above F"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			repo(t, map[string]string{"go.mod": goMod, "a.go": "package a\n\nfunc F() {}\n", "b.go": tc.file})
			wantOne(t, check(t, "b.go"), "b.go", tc.line, "copy-of marker does not parse: ", tc.part, "write \"copy-of: <source>")
		})
	}
}

func TestMarkerForms(t *testing.T) {
	repo(t, map[string]string{"go.mod": goMod, "a.go": "package a\n\nfunc F() {}\n\nvar V, W = 1, 2\n"})
	cases := []struct{ name, file string }{
		{"package doc between", "//copy-of:a.go\n\n// Package b is b.\npackage b\n\nfunc F() {}\n\nvar V, W = 1, 2\n"},
		{"build line after", "//\tcopy-of: a.go\n//go:build linux\n\npackage b\n\nfunc F() {}\n\nvar (\n\tV, W = 1, 2\n)\n"},
		{"group member", "package b\n\nvar (\n\t// copy-of: a.go W\n\tV, W = 1, 2\n)\n"},
		{"group doc", "package b\n\n// copy-of: a.go V\nvar (\n\tV, W = 1, 2\n)\n"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if err := os.WriteFile("b.go", []byte(tc.file), 0o644); err != nil {
				t.Fatal(err)
			}
			wantNone(t, check(t, "b.go"))
		})
	}
}

func TestInput(t *testing.T) {
	t.Run("empty", func(t *testing.T) {
		repo(t, nil)
		wantNone(t, check(t))
	})
	t.Run("sorted", func(t *testing.T) {
		repo(t, map[string]string{"go.mod": goMod, "b.go": "// copy-of: x.go\npackage b\n", "a.go": "// copy-of: y.go\n// copy-of:\npackage a\n"})
		got := check(t, "b.go", "a.go")
		want := []string{"a.go\t1\t", "a.go\t2\t", "b.go\t1\t"}
		if len(got) != len(want) {
			t.Fatalf("got %q", got)
		}
		for i := range want {
			if !strings.HasPrefix(got[i], want[i]) {
				t.Errorf("line %d = %q, want prefix %q", i, got[i], want[i])
			}
		}
	})
	t.Run("unreadable", func(t *testing.T) {
		repo(t, nil)
		if _, err := run(strings.NewReader("gone.go"), &bytes.Buffer{}, testConfig); err == nil {
			t.Error("a missing input file ran")
		}
	})
	t.Run("other extension", func(t *testing.T) {
		repo(t, map[string]string{"x.md": "// copy-of: a.go\n"})
		if _, err := run(strings.NewReader("x.md"), &bytes.Buffer{}, testConfig); err == nil {
			t.Error("a Markdown input ran")
		}
	})
	t.Run("control characters quoted", func(t *testing.T) {
		repo(t, map[string]string{"go.mod": goMod, "b\tc.go": "// copy-of: x.go\npackage b\n"})
		got := check(t, "b\tc.go")
		if len(got) != 1 || !strings.HasPrefix(got[0], `"b\tc.go"`+"\t1\t") {
			t.Errorf("got %q", got)
		}
	})
}

// TestLister runs copy-of-files.sh in a git repository and checks what it
// lists, then feeds that list to the checker as the job does.
func TestLister(t *testing.T) {
	script, err := filepath.Abs("../copy-of-files.sh")
	if err != nil {
		t.Fatal(err)
	}
	list := func(t *testing.T) []byte {
		t.Helper()
		t.Setenv("GIT_CONFIG_GLOBAL", os.DevNull)
		for _, args := range [][]string{{"init", "-q"}, {"add", "-A"}} {
			if out, err := exec.Command("git", args...).CombinedOutput(); err != nil {
				t.Fatalf("git %v: %v\n%s", args, err, out)
			}
		}
		out, err := exec.Command("bash", script).Output()
		if err != nil {
			t.Fatalf("copy-of-files.sh: %v", err)
		}
		return out
	}
	t.Run("no markers", func(t *testing.T) {
		repo(t, map[string]string{"go.mod": goMod, "a.go": "package a\n\n// see copy-of: elsewhere\nvar x = \"// copy-of: a.go\"\n"})
		if out := list(t); len(out) != 0 {
			t.Errorf("listed %q", out)
		}
	})
	t.Run("markers", func(t *testing.T) {
		marked := "// copy-of: a.go\npackage b\n"
		repo(t, map[string]string{
			"go.mod": goMod, "a.go": "package a\n", "b.go": marked,
			"x/y/c.go":              "package c\n\n  //copy-of: a.go F\nfunc F() {}\n",
			"d.ts":                  "// copy-of: e.ts\n",
			"testdata/f.go":         marked,
			"x/testdata/g.go":       marked,
			"vendor/h.go":           marked,
			"web/node_modules/i.ts": "// copy-of: e.ts\n",
			"j.txt":                 marked,
		})
		out := list(t)
		got := strings.Split(strings.TrimSuffix(string(out), "\x00"), "\x00")
		slices.Sort(got)
		if want := []string{"b.go", "d.ts", "x/y/c.go"}; !slices.Equal(got, want) {
			t.Errorf("listed %q, want %q", got, want)
		}
		if err := os.Remove("d.ts"); err != nil {
			t.Fatal(err)
		}
		var res bytes.Buffer
		if _, err := run(bytes.NewReader(bytes.ReplaceAll(out, []byte("d.ts\x00"), nil)), &res, testConfig); err != nil {
			t.Fatal(err)
		}
		if n := strings.Count(res.String(), "\n"); n != 1 || !strings.HasPrefix(res.String(), "x/y/c.go\t3\t") {
			t.Errorf("checked the listed files to %q", res.String())
		}
	})
}

// TestRepoPathLikeRemote pins that a repository file at a path shaped like
// a module file and that module file are parsed apart, in either order.
func TestRepoPathLikeRemote(t *testing.T) {
	goProxy(t, goMods)
	const local = "example.com/lib@v1.0.0/lib.go"
	files := map[string]string{
		"go.mod": goMod,
		local:    "// copy-of: a/a.go\n\npackage lib\n\nfunc Sum(a, b int) int { return a - b }\n",
		"a/a.go": "package a\n\nfunc Sum(a, b int) int { return a - b }\n",
		"b/b.go": "// copy-of: example.com/lib@v1.0.0/lib.go\n\npackage b\n\nfunc Sum(a, b int) int { return a + b }\n\nfunc Old() int { return 1 }\n",
	}
	for _, order := range [][]string{{local, "b/b.go"}, {"b/b.go", local}} {
		t.Run(order[0], func(t *testing.T) {
			repo(t, files)
			wantNone(t, check(t, order...))
		})
	}
}
