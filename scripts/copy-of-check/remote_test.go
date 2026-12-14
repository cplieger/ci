package main

import (
	"archive/tar"
	"bytes"
	"cmp"
	"compress/gzip"
	"context"
	"crypto/sha512"
	"encoding/base64"
	"encoding/json"
	"errors"
	"maps"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"golang.org/x/mod/module"
	modzip "golang.org/x/mod/zip"
)

// goProxy serves mods, keyed module@version, from a file:// GOPROXY with a
// private module cache, so the go command fetches nothing from the network.
func goProxy(t *testing.T, mods map[string]map[string]string) {
	t.Helper()
	base := t.TempDir()
	versions := map[string][]string{}
	for key, files := range mods {
		mod, version, _ := strings.Cut(key, "@")
		src := t.TempDir()
		writeTree(t, src, files)
		esc, err := module.EscapePath(mod)
		if err != nil {
			t.Fatal(err)
		}
		dir := filepath.Join(base, filepath.FromSlash(esc), "@v")
		if err := os.MkdirAll(dir, 0o755); err != nil {
			t.Fatal(err)
		}
		var zip bytes.Buffer
		if err := modzip.CreateFromDir(&zip, module.Version{Path: mod, Version: version}, src); err != nil {
			t.Fatal(err)
		}
		info := `{"Version":"` + version + `","Time":"2026-01-01T00:00:00Z"}`
		for ext, data := range map[string][]byte{".info": []byte(info), ".mod": []byte(files["go.mod"]), ".zip": zip.Bytes()} {
			if err := os.WriteFile(filepath.Join(dir, version+ext), data, 0o644); err != nil {
				t.Fatal(err)
			}
		}
		versions[dir] = append(versions[dir], version)
	}
	for dir, vs := range versions {
		if err := os.WriteFile(filepath.Join(dir, "list"), []byte(strings.Join(vs, "\n")+"\n"), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	goEnv(t, "file://"+filepath.ToSlash(base))
}

// goEnv points the go command at proxy with a private module cache, which
// go clean empties since the cache is read-only to t.TempDir's removal.
func goEnv(t *testing.T, proxy string) {
	t.Helper()
	cache := t.TempDir()
	for k, v := range map[string]string{
		"GOPROXY": proxy, "GOSUMDB": "off", "GOFLAGS": "", "GOPRIVATE": "", "GONOPROXY": "",
		"GOTOOLCHAIN": "local", "GOMODCACHE": cache,
	} {
		t.Setenv(k, v)
	}
	t.Cleanup(func() {
		// t.Context is already cancelled in a cleanup.
		cmd := exec.CommandContext(context.Background(), "go", "clean", "-modcache")
		cmd.Env = append(os.Environ(), "GOMODCACHE="+cache)
		if out, err := cmd.CombinedOutput(); err != nil {
			t.Errorf("go clean -modcache: %v: %s", err, out)
		}
	})
}

func writeTree(t *testing.T, dir string, files map[string]string) {
	t.Helper()
	for p, s := range files {
		full := filepath.Join(dir, filepath.FromSlash(p))
		if err := os.MkdirAll(filepath.Dir(full), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(full, []byte(s), 0o644); err != nil {
			t.Fatal(err)
		}
	}
}

const libMod = "module example.com/lib\n\ngo 1.21\n"

var goMods = map[string]map[string]string{
	"example.com/lib@v1.0.0": {
		"go.mod":      libMod,
		"lib.go":      "package lib\n\n// Sum adds.\nfunc Sum(a, b int) int {\n\treturn a + b\n}\n\nfunc Old() int { return 1 }\n",
		"sub/opts.go": "package sub\n\nconst Hold = 150\n\nfunc Opt() int { return Hold }\n",
		"chain/c.go":  "// copy-of: lib.go\n\npackage chain\n\nfunc Sum(a, b int) int { return a + b }\n",
	},
	"example.com/lib@v1.1.0": {
		"go.mod":      libMod,
		"lib.go":      "package lib\n\nfunc Sum(a, b int) int { return a + b }\n",
		"sub/opts.go": "package sub\n\nconst Hold = 150\n\nfunc Opt() int { return Hold }\n",
	},
	"example.com/moved@v1.0.0": {
		"go.mod": "module example.com/moved\n\ngo 1.21\n",
		"m.go":   "package moved\n\n" + sumBody,
	},
	"example.com/moved@v1.1.0": {
		"go.mod":   "module example.com/moved\n\ngo 1.21\n",
		"sub/m.go": "package sub\n\n" + sumBody,
	},
	"example.com/empty@v1.0.0": {
		"go.mod":   "module example.com/empty\n\ngo 1.21\n",
		"sub/x.go": "package sub\n\nfunc Sum(a, b int) int { return a + b }\n",
	},
}

func goCopy(marker, body string) string {
	return "package b\n\n// " + marker + "\n" + body
}

const sumBody = "func Sum(a, b int) int { return a + b }\n"

func TestGoRemote(t *testing.T) {
	cases := []struct {
		name, module, require, copy, line string
		parts                             []string
	}{
		{"symbol", "", "", goCopy("copy-of: example.com/lib@v1.0.0 Sum", sumBody), "", nil},
		{"symbol at the pin", "", "v1.0.0", goCopy("copy-of: example.com/lib@v1.0.0 Sum", sumBody), "", nil},
		{"file", "", "", "// copy-of: example.com/lib@v1.0.0/sub/opts.go\n\npackage opts\n\nconst Hold = 150\n\nfunc Opt() int {\n\treturn Hold\n}\n", "", nil},
		{"moved fork point", "example.com/moved", "v1.1.0", goCopy("copy-of: example.com/moved@v1.0.0 Sum", sumBody), "", nil},
		{"fork point", "", "v1.1.0", goCopy("copy-of: example.com/lib@v1.0.0 Old", "func Old() int { return 1 }\n"), "", nil},
		{
			"differs", "", "", goCopy("copy-of: example.com/lib@v1.0.0 Sum", "func Sum(a, b int) int { return a - b }\n"), "3",
			[]string{`Sum differs from the source example.com/lib@v1.0.0: copy line 4 "-" vs source line 5 "+"`},
		},
		{
			"pin differs", "", "v1.1.0", goCopy("copy-of: example.com/lib@v1.0.0 Sum", sumBody), "3",
			[]string{"go.mod pins example.com/lib at v1.1.0, where the source example.com/lib@v1.1.0 Sum still exists, but the marker names v1.0.0; set the marker's version to v1.1.0"},
		},
		{
			"file pin differs", "", "v1.1.0", "// copy-of: example.com/lib@v1.0.0/sub/opts.go\npackage opts\n", "1",
			[]string{"where the source example.com/lib@v1.1.0/sub/opts.go still exists"},
		},
		{
			"missing module", "", "", goCopy("copy-of: example.com/nope@v1.0.0 Sum", sumBody), "3",
			[]string{"the source module example.com/nope@v1.0.0 cannot be fetched (", "fix the module path or version"},
		},
		{
			"missing version", "", "", goCopy("copy-of: example.com/lib@v1.9.0 Sum", sumBody), "3",
			[]string{"the source module example.com/lib@v1.9.0 cannot be fetched ("},
		},
		{
			"missing file", "", "", "// copy-of: example.com/lib@v1.0.0/gone.go\npackage b\n", "1",
			[]string{"the source example.com/lib@v1.0.0/gone.go does not exist in example.com/lib@v1.0.0"},
		},
		{
			"missing symbol", "", "", goCopy("copy-of: example.com/lib@v1.0.0 Nope", "func Nope() {}\n"), "3",
			[]string{"the source example.com/lib@v1.0.0 declares no Nope"},
		},
		{
			"missing at the pin and the marker", "", "v1.1.0", goCopy("copy-of: example.com/lib@v1.0.0 Nope", "func Nope() {}\n"), "3",
			[]string{"the source example.com/lib@v1.0.0 declares no Nope"},
		},
		{
			"no root package", "", "", goCopy("copy-of: example.com/empty@v1.0.0 Sum", sumBody), "3",
			[]string{"the module root of example.com/empty@v1.0.0 holds no Go package to look Sum up in"},
		},
		{
			"chained", "", "", "// copy-of: example.com/lib@v1.0.0/chain/c.go\n\npackage chain\n\n" + sumBody, "1",
			[]string{"the source example.com/lib@v1.0.0/chain/c.go itself carries a copy-of marker (example.com/lib@v1.0.0/chain/c.go:1)"},
		},
	}
	goProxy(t, goMods)
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			mod := goMod
			if tc.require != "" {
				mod += "\nrequire " + cmp.Or(tc.module, "example.com/lib") + " " + tc.require + "\n"
			}
			repo(t, map[string]string{"go.mod": mod, "b/b.go": tc.copy})
			got := check(t, "b/b.go")
			if tc.parts == nil {
				wantNone(t, got)
				return
			}
			wantOne(t, got, "b/b.go", tc.line, tc.parts...)
		})
	}
	t.Run("go.mod does not parse", func(t *testing.T) {
		repo(t, map[string]string{"go.mod": goMod + "require (\n", "b/b.go": goCopy("copy-of: example.com/lib@v1.0.0 Sum", sumBody)})
		wantOne(t, check(t, "b/b.go"), "b/b.go", "3", "go.mod does not parse, so the pin of example.com/lib is unknown")
	})
}

// TestGoRemoteAmbient runs the download under a job's go settings that
// would read or edit a module file, which the fetch must ignore.
func TestGoRemoteAmbient(t *testing.T) {
	goProxy(t, goMods)
	t.Setenv("GOFLAGS", "-modfile=other.mod")
	t.Setenv("GOWORK", filepath.Join(t.TempDir(), "go.work"))
	repo(t, map[string]string{"go.mod": goMod, "b/b.go": goCopy("copy-of: example.com/lib@v1.0.0 Sum", sumBody)})
	wantNone(t, check(t, "b/b.go"))
}

func TestGoRemoteFetchFails(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		http.Error(w, "down", http.StatusInternalServerError)
	}))
	t.Cleanup(srv.Close)
	goEnv(t, srv.URL)
	repo(t, map[string]string{"go.mod": goMod, "b/b.go": goCopy("copy-of: example.com/lib@v1.0.0 Sum", sumBody)})
	wantOne(t, check(t, "b/b.go"), "b/b.go", "3", "the source module example.com/lib@v1.0.0 cannot be fetched (", "500 Internal Server Error")
}

func TestGoRemoteNoGo(t *testing.T) {
	repo(t, map[string]string{"go.mod": goMod, "b/b.go": goCopy("copy-of: example.com/lib@v1.0.0 Sum", sumBody)})
	t.Setenv("PATH", t.TempDir())
	var out bytes.Buffer
	_, err := run(strings.NewReader("b/b.go"), &out, testConfig)
	if err == nil || !strings.Contains(err.Error(), "a marker names the Go module example.com/lib@v1.0.0 and go is not installed") {
		t.Errorf("run = %v, want the missing go command", err)
	}
	if out.Len() != 0 {
		t.Errorf("printed %q", out.String())
	}
}

// npmPkg is one version a test registry serves; integrity overrides the
// tarball's true sha512, and status answers its document instead.
type npmPkg struct {
	files     map[string]string
	integrity string
	status    int
}

// npmRegistry serves pkgs, keyed name@version, as the npm registry does:
// the version document at /<escaped name>/<version>, the package document
// at /<escaped name>, and the tarball the version document names.
func npmRegistry(t *testing.T, pkgs map[string]npmPkg) string {
	t.Helper()
	tarballs := map[string][]byte{}
	docs := map[string][]byte{}
	names := map[string]bool{}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		p := r.URL.EscapedPath()
		if b, ok := tarballs[p]; ok {
			_, _ = w.Write(b)
			return
		}
		if b, ok := docs[p]; ok {
			if b == nil {
				http.Error(w, "down", http.StatusInternalServerError)
				return
			}
			_, _ = w.Write(b)
			return
		}
		if names[p] {
			_, _ = w.Write([]byte(`{}`))
			return
		}
		http.NotFound(w, r)
	}))
	t.Cleanup(srv.Close)
	for key, pkg := range pkgs {
		at := strings.LastIndex(key, "@")
		name, version := key[:at], key[at+1:]
		escaped := "/" + strings.Replace(name, "/", "%2F", 1)
		names[escaped] = true
		tgz := packTarball(t, pkg.files)
		sum := sha512.Sum512(tgz)
		integrity := "sha512-" + base64.StdEncoding.EncodeToString(sum[:])
		if pkg.integrity != "" {
			integrity = pkg.integrity
		}
		tarPath := "/tarballs/" + strings.NewReplacer("@", "", "/", "-").Replace(key) + ".tgz"
		tarballs[tarPath] = tgz
		doc, err := json.Marshal(map[string]any{"dist": map[string]string{"tarball": srv.URL + tarPath, "integrity": integrity}})
		if err != nil {
			t.Fatal(err)
		}
		if pkg.status != 0 {
			doc = nil
		}
		docs[escaped+"/"+version] = doc
	}
	return srv.URL
}

// packTarball packs files under package/, as npm pack does.
func packTarball(t *testing.T, files map[string]string) []byte {
	t.Helper()
	var buf bytes.Buffer
	zw := gzip.NewWriter(&buf)
	tw := tar.NewWriter(zw)
	for _, p := range slices.Sorted(maps.Keys(files)) {
		if err := tw.WriteHeader(&tar.Header{Name: "package/" + p, Mode: 0o644, Size: int64(len(files[p])), Typeflag: tar.TypeReg}); err != nil {
			t.Fatal(err)
		}
		if _, err := tw.Write([]byte(files[p])); err != nil {
			t.Fatal(err)
		}
	}
	if err := errors.Join(tw.Close(), zw.Close()); err != nil {
		t.Fatal(err)
	}
	return buf.Bytes()
}

const settleTS = "export function settle(x: number): number {\n  return x / 2;\n}\n"

func libFiles(version string, extra map[string]string) map[string]string {
	files := map[string]string{
		"package.json": `{"name": "@scope/lib", "version": "` + version + `", "exports": {".": "./src/index.ts", "./strip": "./src/strip.ts"}}`,
		"src/strip.ts": tick(stripTS),
		"README.md":    "not read",
	}
	maps.Copy(files, extra)
	return files
}

func npmPackages() map[string]npmPkg {
	return map[string]npmPkg{
		"@scope/lib@1.0.0": {files: libFiles("1.0.0", map[string]string{
			"src/index.ts": "export * from \"./strip.js\";\nexport { settle } from \"./settle.js\";\n" +
				"export { settle as resolve } from \"./settle.js\";\nconst local = 1;\nexport { local };\n",
			"src/settle.ts": settleTS,
			"src/chain.ts":  "// copy-of: src/strip.ts\nexport const A = 1;\n",
		})},
		"@scope/lib@1.1.0": {files: libFiles("1.1.0", map[string]string{"src/index.ts": "export * from \"./strip.js\";\n"})},
		"@scope/lib@1.2.0": {files: libFiles("1.2.0", map[string]string{"src/index.ts": "export * from \"./strip.js\";\n", "src/settle.ts": settleTS})},
		"@scope/ext@1.0.0": {files: map[string]string{
			"package.json": `{"exports": {".": {"node": "./src/node.ts", "default": "./src/index.ts"}}}`,
			"src/index.ts": "export { gone } from \"./missing.js\";\nexport * from \"dep\";\n",
		}},
		"@scope/star@1.0.0": {files: map[string]string{
			"package.json": `{"exports": "./src/index.ts"}`,
			"src/index.ts": "export * from \"dep\";\nexport * from \"./local.js\";\n",
			"src/local.ts": settleTS,
		}},
		"@scope/str@1.0.0":  {files: map[string]string{"package.json": `{"exports": "./src/i.ts"}`, "src/i.ts": "export * from \"./s/index.js\";\n", "src/s/index.ts": settleTS}},
		"@scope/main@1.0.0": {files: map[string]string{"package.json": `{"main": "i.ts"}`, "i.ts": settleTS}},
		"@scope/js@1.0.0":   {files: map[string]string{"package.json": `{"exports": {".": {"import": "./dist/index.js"}}}`}},
		"@scope/none@1.0.0": {files: map[string]string{"package.json": `{"name": "@scope/none"}`}},
		"@scope/bad@1.0.0":  {files: libFiles("1.0.0", nil), integrity: "sha512-" + base64.StdEncoding.EncodeToString(make([]byte, 64))},
		"@scope/down@1.0.0": {files: libFiles("1.0.0", nil), status: http.StatusInternalServerError},
	}
}

func tsCopy(marker, body string) string { return "// " + marker + "\n" + body }

const settleCopy = "function settle(x: number): number { return x / 2 }\n"

func lockFile(entries string) string {
	return `{"lockfileVersion": 3, "packages": {"": {"name": "web"}, ` + entries + `}}`
}

func TestTSRemote(t *testing.T) {
	needTS(t)
	cfg := testConfig
	cfg.npmRegistry = npmRegistry(t, npmPackages())
	tabs := strings.Replace(tick(tabsTS), "copy-of: src/strip.ts", "copy-of: @scope/lib@1.0.0/src/strip.ts", 1)
	cases := []struct {
		name, lock, copy, line string
		parts                  []string
	}{
		{"file", "", tabs, "", nil},
		{"file symbol", "", tsCopy("copy-of: @scope/lib@1.0.0/src/settle.ts settle", settleCopy), "", nil},
		{"entry export star", "", tsCopy("copy-of: @scope/lib@1.0.0 TOUCH_DRAG", "const TOUCH_DRAG: DragActivation = { holdMs: 150, slopPx: 8 };\n"), "", nil},
		{"entry export from", "", tsCopy("copy-of: @scope/lib@1.0.0 settle", settleCopy), "", nil},
		{"entry local export", "", tsCopy("copy-of: @scope/lib@1.0.0 local", "const local = 1;\n"), "", nil},
		{"entry string exports", "", tsCopy("copy-of: @scope/str@1.0.0 settle", settleCopy), "", nil},
		{"entry star after another package", "", tsCopy("copy-of: @scope/star@1.0.0 settle", settleCopy), "", nil},
		{"entry main", "", tsCopy("copy-of: @scope/main@1.0.0 settle", settleCopy), "", nil},
		{"at the pin", `"node_modules/@scope/lib": {"version": "1.0.0"}`, tabs, "", nil},
		{"fork point", `"node_modules/@scope/lib": {"version": "1.1.0"}`, tsCopy("copy-of: @scope/lib@1.0.0/src/settle.ts settle", settleCopy), "", nil},
		{"entry fork point", `"node_modules/@scope/lib": {"version": "1.1.0"}`, tsCopy("copy-of: @scope/lib@1.0.0 local", "const local = 1;\n"), "", nil},
		{"nested install is no pin", `"node_modules/x/node_modules/ui": {"name": "@scope/lib", "version": "1.1.0"}`, tabs, "", nil},
		{
			"differs", "", tsCopy("copy-of: @scope/lib@1.0.0 settle", "function settle(x: number): number { return x / 3 }\n"), "1",
			[]string{`settle differs from the source @scope/lib@1.0.0: copy line 2 "3" vs source line 2 "2"`},
		},
		{
			"pin differs", `"node_modules/@scope/lib": {"version": "1.1.0"}`, tabs, "1",
			[]string{"package-lock.json pins @scope/lib at 1.1.0, where the source @scope/lib@1.1.0/src/strip.ts still exists, but the marker names 1.0.0; set the marker's version to 1.1.0"},
		},
		{
			"second pin differs", `"node_modules/@scope/lib": {"version": "1.1.0"}, "node_modules/ui": {"name": "@scope/lib", "version": "1.2.0"}`,
			tsCopy("copy-of: @scope/lib@1.0.0/src/settle.ts settle", settleCopy), "1",
			[]string{"package-lock.json pins @scope/lib at 1.2.0, where the source @scope/lib@1.2.0/src/settle.ts settle still exists"},
		},
		{
			"alias pin differs", `"node_modules/ui": {"name": "@scope/lib", "version": "1.1.0"}`, tabs, "1",
			[]string{"package-lock.json pins @scope/lib at 1.1.0"},
		},
		{
			"entry symbol pin differs", `"node_modules/@scope/lib": {"version": "1.1.0"}`,
			tsCopy("copy-of: @scope/lib@1.0.0 TOUCH_DRAG", "const TOUCH_DRAG: DragActivation = { holdMs: 150, slopPx: 8 };\n"), "1",
			[]string{"where the source @scope/lib@1.1.0 TOUCH_DRAG still exists"},
		},
		{"lockfile does not parse", "", tabs, "1", []string{"package-lock.json does not parse, so the pin of @scope/lib is unknown"}},
		{
			"lockfile version 1", "", tabs, "1",
			[]string{"package-lock.json is lockfileVersion 1, which records no packages map, so the pin of @scope/lib is unknown; regenerate it with npm 7 or later"},
		},
		{
			"renamed export", "", tsCopy("copy-of: @scope/lib@1.0.0 resolve", "function resolve(x: number): number { return x / 2 }\n"), "1",
			[]string{"@scope/lib@1.0.0/src/index.ts exports resolve as a rename of settle", "@scope/lib@1.0.0/<file> settle"},
		},
		{"entry lacks symbol", "", tsCopy("copy-of: @scope/lib@1.0.0 nope", "const nope = 1;\n"), "1", []string{"the package @scope/lib@1.0.0 exports no nope from its entry"}},
		{"file lacks symbol", "", tsCopy("copy-of: @scope/lib@1.0.0/src/settle.ts nope", "const nope = 1;\n"), "1", []string{"the source @scope/lib@1.0.0/src/settle.ts declares no nope"}},
		{"missing file", "", "// copy-of: @scope/lib@1.0.0/src/gone.ts\nexport {};\n", "1", []string{"the package @scope/lib@1.0.0 ships no src/gone.ts"}},
		{"missing package", "", "// copy-of: @scope/nope@1.0.0/src/a.ts\nexport {};\n", "1", []string{"the npm registry has no package @scope/nope; fix the package name"}},
		{"missing version", "", "// copy-of: @scope/lib@9.9.9/src/a.ts\nexport {};\n", "1", []string{"the npm registry has no version 9.9.9 of @scope/lib; fix the version"}},
		{"bad integrity", "", "// copy-of: @scope/bad@1.0.0/src/strip.ts\nexport {};\n", "1", []string{"the tarball of @scope/bad@1.0.0 does not match its sha512 integrity"}},
		{"registry fails", "", "// copy-of: @scope/down@1.0.0/src/strip.ts\nexport {};\n", "1", []string{"the npm registry answered 500 for @scope/down@1.0.0; rerun once it answers"}},
		{"re-export file missing", "", tsCopy("copy-of: @scope/ext@1.0.0 gone", "const gone = 1;\n"), "1", []string{`@scope/ext@1.0.0/src/index.ts re-exports from "./missing.js", which the package ships no TypeScript file for`}},
		{"re-export from a package", "", tsCopy("copy-of: @scope/ext@1.0.0 other", "const other = 1;\n"), "1", []string{`@scope/ext@1.0.0/src/index.ts re-exports from "dep", another package this check does not follow`}},
		{"entry is not TypeScript", "", tsCopy("copy-of: @scope/js@1.0.0 settle", settleCopy), "1", []string{`the entry "dist/index.js" of @scope/js@1.0.0 is not a TypeScript file`}},
		{"no entry", "", tsCopy("copy-of: @scope/none@1.0.0 settle", settleCopy), "1", []string{"the package @scope/none@1.0.0 has no entry to look settle up from"}},
		{
			"chained", "", "// copy-of: @scope/lib@1.0.0/src/chain.ts\nconst A = 1;\n", "1",
			[]string{"the source @scope/lib@1.0.0/src/chain.ts itself carries a copy-of marker (@scope/lib@1.0.0/src/chain.ts:1)"},
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			files := map[string]string{"package.json": pkgJSON, "src/tabs.ts": tc.copy}
			switch {
			case tc.name == "lockfile does not parse":
				files["package-lock.json"] = "{"
			case tc.name == "lockfile version 1":
				files["package-lock.json"] = `{"lockfileVersion": 1, "dependencies": {"@scope/lib": {"version": "2.0.0"}}}`
			case tc.lock != "":
				files["package-lock.json"] = lockFile(tc.lock)
			}
			repo(t, files)
			got := checkWith(t, cfg, "src/tabs.ts")
			if tc.parts == nil {
				wantNone(t, got)
				return
			}
			wantOne(t, got, "src/tabs.ts", tc.line, tc.parts...)
		})
	}
	t.Run("registry unreachable", func(t *testing.T) {
		srv := httptest.NewServer(http.NotFoundHandler())
		srv.Close()
		down := testConfig
		down.npmRegistry = srv.URL
		repo(t, map[string]string{"package.json": pkgJSON, "src/tabs.ts": tabs})
		wantOne(t, checkWith(t, down, "src/tabs.ts"), "src/tabs.ts", "1", "the npm registry cannot be read for @scope/lib@1.0.0 (", "rerun once it answers")
	})
	t.Run("no registry", func(t *testing.T) {
		repo(t, map[string]string{"package.json": pkgJSON, "src/tabs.ts": tabs})
		var out bytes.Buffer
		_, err := run(strings.NewReader("src/tabs.ts"), &out, testConfig)
		if err == nil || !strings.Contains(err.Error(), "a marker names the npm package @scope/lib@1.0.0, so pass -npm-registry") {
			t.Errorf("run = %v, want the missing registry", err)
		}
	})
}
