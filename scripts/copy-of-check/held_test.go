package main

import (
	"maps"
	"strings"
	"testing"
)

// holdDoc holds every copy the held tests keep, citing it as holdCite.
const (
	holdDoc  = "# X\n\n## Rollback\n\nThe reader in `b/` stays until the rehearsal retires it.\n"
	holdCite = `docs/hold.md "Rollback"`
)

func TestHeldGo(t *testing.T) {
	cases := []struct {
		name, require, marker, body, doc string
		parts                            []string
	}{
		{"below the pin where the source is gone", "v1.1.0", "copy-of: example.com/lib@v1.0.0 Old held: " + holdCite, "func Old() int { return 1 }\n", holdDoc, nil},
		{"below the pin where the source still exists", "v1.1.0", "copy-of: example.com/lib@v1.0.0 Sum held: " + holdCite, sumBody, holdDoc, nil},
		{"tabs", "v1.1.0", "copy-of: example.com/lib@v1.0.0 Sum\theld: docs/hold.md\t\"Rollback\"", sumBody, holdDoc, nil},
		{"replaced by its own path at the pin", "v1.1.0\nreplace example.com/lib v1.1.0 => example.com/lib v1.1.0", "copy-of: example.com/lib@v1.0.0 Sum held: " + holdCite, sumBody, holdDoc, nil},
		{
			"replaced to the marker's version", "v1.1.0\nreplace example.com/lib => example.com/lib v1.0.0", "copy-of: example.com/lib@v1.0.0 Sum held: " + holdCite, sumBody, holdDoc,
			[]string{"go.mod pins example.com/lib at v1.0.0, and held: keeps a copy below the pin, which v1.0.0 is not"},
		},
		{
			"replaced by a path", "v1.1.0\nreplace example.com/lib => ./lib", "copy-of: example.com/lib@v1.0.0 Sum held: " + holdCite, sumBody, holdDoc,
			[]string{"go.mod replaces example.com/lib with ./lib, so the version the build uses is not one of example.com/lib this check can fetch; name the replacement as the source, or drop the replace"},
		},
		{
			"replaced by a fork", "v1.1.0\nreplace example.com/lib v1.1.0 => example.com/fork v1.4.5", "copy-of: example.com/lib@v1.1.0 Sum", sumBody, holdDoc,
			[]string{"go.mod replaces example.com/lib with example.com/fork v1.4.5"},
		},
		{
			"replace does not chain", "v1.0.0\nreplace example.com/lib v1.0.0 => example.com/lib v1.1.0\nreplace example.com/lib v1.1.0 => example.com/lib v1.9.0",
			"copy-of: example.com/lib@v1.1.0 Sum", sumBody, holdDoc, nil,
		},
		{
			"versioned replace beats versionless", "v1.1.0\nreplace example.com/lib => ./lib\nreplace example.com/lib v1.1.0 => example.com/lib v1.0.0",
			"copy-of: example.com/lib@v1.0.0 Sum", sumBody, holdDoc, nil,
		},
		{
			"versioned replace beats versionless in either order", "v1.1.0\nreplace example.com/lib v1.1.0 => example.com/lib v1.0.0\nreplace example.com/lib => ./lib",
			"copy-of: example.com/lib@v1.0.0 Sum", sumBody, holdDoc, nil,
		},
		{
			"conflicting replaces", "v1.0.0\nreplace example.com/lib v1.0.0 => example.com/lib v1.1.0\nreplace example.com/lib v1.0.0 => example.com/lib v1.0.0",
			"copy-of: example.com/lib@v1.0.0 Sum", sumBody, holdDoc,
			[]string{"go.mod replaces example.com/lib v1.0.0 twice, with example.com/lib v1.1.0 and example.com/lib v1.0.0, which the go command refuses; keep one"},
		},
		{"replace of an unpinned version", "v1.1.0\nreplace example.com/lib v1.0.0 => ./lib", "copy-of: example.com/lib@v1.1.0 Sum", sumBody, holdDoc, nil},
		{"quoted keyword", "v1.1.0", `copy-of: example.com/lib@v1.0.0 Sum held: docs/hold.md "Why held: b/"`, sumBody, "## Why held: b/\n\nb/\n", nil},
		{
			"compared at its own version", "v1.1.0", "copy-of: example.com/lib@v1.0.0 Sum held: " + holdCite, "func Sum(a, b int) int { return a - b }\n", holdDoc,
			[]string{"Sum differs from the source example.com/lib@v1.0.0"},
		},
		{
			"at the pin", "v1.0.0", "copy-of: example.com/lib@v1.0.0 Sum held: " + holdCite, sumBody, holdDoc,
			[]string{"go.mod pins example.com/lib at v1.0.0, and held: keeps a copy below the pin, which v1.0.0 is not; drop held:, and the pin rule then says whether the version must move"},
		},
		{
			"above the pin", "v1.0.0", "copy-of: example.com/lib@v1.1.0 Sum held: " + holdCite, sumBody, holdDoc,
			[]string{"go.mod pins example.com/lib at v1.0.0, and held: keeps a copy below the pin, which v1.1.0 is not"},
		},
		{
			"not pinned", "", "copy-of: example.com/lib@v1.0.0 Sum held: " + holdCite, sumBody, holdDoc,
			[]string{"go.mod does not pin example.com/lib, so v1.0.0 is already a fork point that stays fixed, and held: keeps a copy only below a pin; drop held:"},
		},
		{
			"section names another path", "v1.1.0", "copy-of: example.com/lib@v1.0.0 Sum held: " + holdCite, sumBody, "## Rollback\n\nc/\n",
			[]string{`the section "Rollback" of docs/hold.md names neither b/b.go nor a directory holding it`},
		},
		{
			"section removed", "v1.1.0", "copy-of: example.com/lib@v1.0.0 Sum held: " + holdCite, sumBody, "## Other\n\nb/\n",
			[]string{`docs/hold.md has no section "Rollback", so the hold it recorded was lifted or the citation is wrong`},
		},
		{
			"consts", "v1.1.0", "copy-of: example.com/lib@v1.0.0/sub/opts.go consts held: " + holdCite, "", holdDoc,
			[]string{"consts compares only the constants of a copy the user ruled, and held: compares the whole copy at its version; drop consts"},
		},
		{
			"ruled below the pin", "v1.1.0", "copy-of: example.com/lib@v1.0.0 Sum ruled: " + holdCite, sumBody, holdDoc,
			[]string{"go.mod pins example.com/lib at v1.1.0, where the source example.com/lib@v1.1.0 Sum still exists, but the marker names v1.0.0"},
		},
		{
			"ruled above the pin", "v1.0.0", "copy-of: example.com/lib@v1.1.0 Sum ruled: " + holdCite, sumBody, holdDoc,
			[]string{"go.mod pins example.com/lib at v1.0.0, where the source example.com/lib@v1.0.0 Sum still exists, but the marker names v1.1.0"},
		},
	}
	goProxy(t, goMods)
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			mod := goMod
			if tc.require != "" {
				mod += "\nrequire example.com/lib " + tc.require + "\n"
			}
			copyFile := goCopy(tc.marker, tc.body)
			line := "3"
			if tc.body == "" {
				copyFile, line = "// "+tc.marker+"\npackage opts\n\nconst Hold = 150\n", "1"
			}
			repo(t, map[string]string{"go.mod": mod, "b/b.go": copyFile, "docs/hold.md": tc.doc})
			got := check(t, "b/b.go")
			if tc.parts == nil {
				wantNone(t, got)
				return
			}
			wantOne(t, got, "b/b.go", line, tc.parts...)
		})
	}
	t.Run("one doc for both keywords", func(t *testing.T) {
		repo(t, map[string]string{
			"go.mod": goMod + "\nrequire example.com/lib v1.1.0\n", "docs/x.md": "",
			"b/b.go": "package b\n\n// copy-of: example.com/lib@v1.0.0 Sum held: docs \"Rollback\"\n" + sumBody +
				"\n// copy-of: example.com/lib@v1.1.0 Old ruled: docs \"Rollback\"\nfunc Old() int { return 1 }\n",
		})
		got := check(t, "b/b.go")
		if len(got) != 2 ||
			!strings.HasSuffix(got[0], "held: cites docs, which is not a file; cite the document that records the hold") ||
			!strings.HasSuffix(got[1], "ruled: cites docs, which is not a file; cite the document that records the ruling") {
			t.Errorf("got %q", got)
		}
	})
	t.Run("missing doc", func(t *testing.T) {
		repo(t, map[string]string{"go.mod": goMod + "\nrequire example.com/lib v1.1.0\n", "b/b.go": goCopy("copy-of: example.com/lib@v1.0.0 Sum held: "+holdCite, sumBody), "docs/other.md": ""})
		wantOne(t, check(t, "b/b.go"), "b/b.go", "3", "held: cites docs/hold.md, which this repository does not hold, so the hold it recorded was lifted")
	})
}

func TestHeldTS(t *testing.T) {
	needTS(t)
	cfg := testConfig
	cfg.npmRegistry = npmRegistry(t, npmPackages())
	tabs := strings.Replace(tick(tabsTS), "copy-of: src/strip.ts", "copy-of: @scope/lib@1.0.0/src/strip.ts", 1)
	held := strings.Replace(tabs, "src/strip.ts", "src/strip.ts held: "+holdCite, 1)
	pin := func(v string) string { return lockFile(`"node_modules/@scope/lib": {"version": "` + v + `"}`) }
	cases := []struct {
		name, copy string
		locks      map[string]string
		parts      []string
	}{
		{"held below the pin", held, map[string]string{"package-lock.json": pin("1.1.0")}, nil},
		{
			"held at the pin", held,
			map[string]string{"package-lock.json": pin("1.0.0")},
			[]string{"package-lock.json pins @scope/lib at 1.0.0, and held: keeps a copy below the pin, which 1.0.0 is not"},
		},
		{"held not pinned", held, nil, []string{"nothing pins @scope/lib, so 1.0.0 is already a fork point"}},
		{
			"shrinkwrap before package-lock", tabs,
			map[string]string{"npm-shrinkwrap.json": pin("1.1.0"), "package-lock.json": pin("1.0.0")},
			[]string{"npm-shrinkwrap.json pins @scope/lib at 1.1.0"},
		},
		{
			"other lockfile", tabs,
			map[string]string{"pnpm-lock.yaml": "lockfileVersion: '9.0'\n"},
			[]string{"pnpm-lock.yaml is a lockfile this check cannot read, so the pin of @scope/lib is unknown; lock the package with npm (package-lock.json)"},
		},
		{
			"linked install", tabs,
			map[string]string{"package-lock.json": lockFile(`"node_modules/@scope/lib": {"resolved": "packages/lib", "link": true}`)},
			[]string{"package-lock.json installs @scope/lib from a git, file, link or URL source, not the registry, so the version the build uses is not one this check can fetch; install it from the registry"},
		},
		{
			"git install", tabs,
			map[string]string{"package-lock.json": lockFile(`"node_modules/@scope/lib": {"version": "1.0.0", "resolved": "git+ssh://git@example.com/lib.git#0123"}`)},
			[]string{"package-lock.json installs @scope/lib from a git, file, link or URL source"},
		},
		{
			"tarball URL install", tabs,
			map[string]string{"package-lock.json": lockFile(`"node_modules/@scope/lib": {"version": "1.0.0", "resolved": "https://example.com/lib-1.0.0.tgz"}`)},
			[]string{"package-lock.json installs @scope/lib from a git, file, link or URL source, not the registry"},
		},
		{
			"version that is no release", tabs,
			map[string]string{"package-lock.json": lockFile(`"node_modules/@scope/lib": {"version": "file:../lib"}`)},
			[]string{"package-lock.json installs @scope/lib from a git, file, link or URL source"},
		},
		{"configured registry install", tabs, nil, nil},
		{"registry install", tabs, map[string]string{"package-lock.json": lockFile(`"node_modules/@scope/lib": {"version": "1.0.0", "resolved": "https://registry.npmjs.org/@scope/lib/-/lib-1.0.0.tgz"}`)}, nil},
		{"other lockfile beside package-lock", tabs, map[string]string{"pnpm-lock.yaml": "x\n", "package-lock.json": pin("1.0.0")}, nil},
		{
			"other lockfile nearer", tabs,
			map[string]string{"src/bun.lock": "{}\n", "package-lock.json": pin("1.0.0")},
			[]string{"src/bun.lock is a lockfile this check cannot read"},
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			files := map[string]string{"package.json": pkgJSON, "src/tabs.ts": tc.copy, "docs/hold.md": "## Rollback\n\nsrc/tabs.ts\n"}
			maps.Copy(files, tc.locks)
			if tc.name == "configured registry install" {
				files["package-lock.json"] = lockFile(`"node_modules/@scope/lib": {"version": "1.0.0", "resolved": "` + cfg.npmRegistry + `/@scope/lib/-/lib-1.0.0.tgz"}`)
			}
			repo(t, files)
			got := checkWith(t, cfg, "src/tabs.ts")
			if tc.parts == nil {
				wantNone(t, got)
				return
			}
			wantOne(t, got, "src/tabs.ts", "1", tc.parts...)
		})
	}
}

func TestFromRegistry(t *testing.T) {
	cases := []struct {
		name, resolved, registry string
		want                     bool
	}{
		{"empty", "", "https://r.example", true},
		{"magic host", "https://Registry.npmjs.org/x/-/x-1.0.0.tgz", "http://127.0.0.1:1/npm", true},
		{"same origin", "https://r.example/x/-/x-1.0.0.tgz", "https://r.example", true},
		{"explicit default port and case", "https://R.example:443/x.tgz", "https://r.example/", true},
		{"under the registry path", "http://r.example/npm/x/-/x-1.0.0.tgz", "http://r.example/npm", true},
		{"outside the registry path", "http://r.example/other/x-1.0.0.tgz", "http://r.example/npm", false},
		{"path sharing a prefix", "http://r.example/npmx/x.tgz", "http://r.example/npm", false},
		{"other scheme", "https://r.example/npm/x.tgz", "http://r.example/npm", false},
		{"other port", "https://r.example:8443/x.tgz", "https://r.example", false},
		{"other host", "https://example.com/x.tgz", "https://r.example", false},
		{"git", "git+https://r.example/x.git", "https://r.example", false},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := fromRegistry(tc.resolved, tc.registry); got != tc.want {
				t.Errorf("fromRegistry(%q, %q) = %v, want %v", tc.resolved, tc.registry, got, tc.want)
			}
		})
	}
}
