package main

import (
	"strings"
	"testing"
)

const constsSrc = `package a

const (
	Slop = 8
	Hold = 150
)

const Name = "x"

var V = 1

func F() {}
`

// constsCopy keeps two of the source's constants, reordered, drops Name and
// changes everything that is not a constant.
const constsCopy = `// copy-of: a/a.go consts ruled: docs/rules.md "Rules"
package b

const (
	Hold = 150
	Slop = 8
)

var V = 2

func Own() {}
`

func TestConsts(t *testing.T) {
	cases := []struct {
		name, from, to, line string
		parts                []string
	}{
		{"kept equal, one deleted", "", "", "", nil},
		{"value differs", "Slop = 8", "Slop = 9", "1", []string{`Slop differs from the source a/a.go: copy line 6 "9" vs source line 4 "8"`}},
		{"no folding", "Slop = 8", "Slop = 4 + 4", "1", []string{`Slop differs`, `copy line 6 "4" vs source line 4 "8"`}},
		{"added", "\tSlop = 8\n", "\tSlop = 8\n\tExtra = 1\n", "1", []string{"the copy adds the constant Extra (line 7), which the source a/a.go does not declare as a constant; a ruled copy keeps only its source's constants, so delete it"}},
		{"a variable made constant", "var V = 2", "const V = 1", "1", []string{"the copy adds the constant V (line 9)"}},
		{"none kept", "const (\n\tHold = 150\n\tSlop = 8\n)\n", "", "1", []string{"the copy keeps none of the constants of the source a/a.go, so consts compares nothing; drop consts to compare the file whole, or drop the copy"}},
		{"without ruled", ` ruled: docs/rules.md "Rules"`, "", "1", []string{"consts compares only the constants of a copy the user ruled, and this marker cites no ruling"}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if !strings.Contains(constsCopy, tc.from) {
				t.Fatalf("fixture lacks %q", tc.from)
			}
			repo(t, map[string]string{"go.mod": goMod, "docs/rules.md": rulesDoc, "a/a.go": constsSrc, "b/b.go": strings.Replace(constsCopy, tc.from, tc.to, 1)})
			got := check(t, "b/b.go")
			if tc.parts == nil {
				wantNone(t, got)
				return
			}
			wantOne(t, got, "b/b.go", tc.line, tc.parts...)
		})
	}
}

const constsSrcTS = `export const STALE = "@cplieger/ui: stale pass";
export const LIMIT = 3, NAME = "n";
let counter = 0;
export function own(): void {}
`

const constsCopyTS = `// copy-of: src/owner.ts consts ruled: docs/rules.md "Rules"

const LIMIT = 3;
export const STALE = "@cplieger/ui: stale pass";
let counter = 5;
function mine() {}
`

func TestConstsTS(t *testing.T) {
	needTS(t)
	cases := []struct {
		name, from, to, line string
		parts                []string
	}{
		{"kept equal, one deleted", "", "", "", nil},
		{"text differs", `"@cplieger/ui: stale pass"`, `"legacy-ui: stale pass"`, "1", []string{`STALE differs from the source src/owner.ts: copy line 4 "\"legacy-ui: stale pass\"" vs source line 1 "\"@cplieger/ui: stale pass\""`}},
		{"added", "function mine", "const asked = new Set<string>();\nfunction mine", "1", []string{"the copy adds the constant asked (line 6)"}},
		{"added blank", "function mine", "const _ = 1;\nfunction mine", "1", []string{"the copy adds the constant _ (line 6)"}},
		{"a let made constant", "let counter = 5", "const counter = 0", "1", []string{"the copy adds the constant counter (line 5)"}},
		{"none kept", "const LIMIT = 3;\nexport const STALE = \"@cplieger/ui: stale pass\";\n", "", "1", []string{"the copy keeps none of the constants of the source src/owner.ts"}},
		{"without ruled", ` ruled: docs/rules.md "Rules"`, "", "1", []string{"consts compares only the constants of a copy the user ruled"}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if !strings.Contains(constsCopyTS, tc.from) {
				t.Fatalf("fixture lacks %q", tc.from)
			}
			repo(t, map[string]string{"package.json": pkgJSON, "docs/rules.md": rulesDoc, "src/owner.ts": constsSrcTS, "src/legacy/owner.ts": strings.Replace(constsCopyTS, tc.from, tc.to, 1)})
			got := check(t, "src/legacy/owner.ts")
			if tc.parts == nil {
				wantNone(t, got)
				return
			}
			wantOne(t, got, "src/legacy/owner.ts", tc.line, tc.parts...)
		})
	}
}

func TestRuledWholeFile(t *testing.T) {
	repo(t, map[string]string{
		"go.mod": goMod, "docs/rules.md": rulesDoc, "radarr/options.go": radarr,
		"sonarr/options.go": strings.Replace(sonarr, "radarr/options.go", `radarr/options.go ruled: docs/rules.md "Rules"`, 1),
	})
	wantNone(t, check(t, "sonarr/options.go"))
}

// TestConstsIota pins that a constant inserted upstream into an iota group
// changes the value of each kept constant after it, and that a blank spec
// holding a deleted constant's place declares nothing to compare.
func TestConstsIota(t *testing.T) {
	cases := []struct {
		name, src, cp string
		parts         []string
	}{
		{"inserted upstream", "const (\n\tA = iota\n\tN\n\tB\n)\n", "const (\n\tA = iota\n\tB\n)\n", []string{`B differs from the source a/a.go: copy line 6 "(iota 1)" vs source line 6 "(iota 2)"`}},
		{"blank placeholder", "const (\n\tA = iota\n\tUnused\n\tB\n)\n", "const (\n\tA = iota\n\t_\n\tB\n)\n", nil},
		{"blank placeholder and assertion", "const (\n\tA = iota\n\tUnused\n\tB\n)\n", "const (\n\tA = iota\n\t_\n\tB\n)\n\nvar _ I = (*T)(nil)\n", nil},
		{"one name of a spec", "const A, B = 1, 2\n", "const A = 1\n", nil},
		{"one name of a spec differs", "const A, B = 1, 2\n", "const A = 2\n", []string{`A differs from the source a/a.go: copy line 4 "2" vs source line 3 "1"`}},
		{"one iota name of a spec", "const A, B = iota, iota\n", "const A = iota\n", nil},
		{"one name of a repeated spec", "const (\n\tA, B = iota, 5\n\tC, D\n)\n", "const (\n\t_, _ = iota, 5\n\tC, _\n)\n", nil},
		{"one name of a spec, typed", "const A, B int = 1, 2\n", "const B = 2\n", []string{`B differs from the source a/a.go: copy line 4 "=" vs source line 3 "int"`}},
		{"blank shifts no place", "const (\n\tA = iota\n\tUnused\n\tB\n)\n", "const (\n\tA = iota\n\tB\n\t_\n)\n", []string{`B differs from the source a/a.go: copy line 6 "(iota 1)" vs source line 6 "(iota 2)"`}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			cp := "// copy-of: a/a.go consts ruled: " + rulesCite + "\npackage b\n\n" + tc.cp
			repo(t, map[string]string{"go.mod": goMod, "docs/rules.md": rulesDoc, "a/a.go": "package a\n\n" + tc.src, "b/b.go": cp})
			got := check(t, "b/b.go")
			if tc.parts == nil {
				wantNone(t, got)
				return
			}
			wantOne(t, got, "b/b.go", "1", tc.parts...)
		})
	}
}
