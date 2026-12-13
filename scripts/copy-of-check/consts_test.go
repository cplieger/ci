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
const constsCopy = `// copy-of: a/a.go consts ruled: .kiro/steering/x.md "Rules"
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
		{"without ruled", ` ruled: .kiro/steering/x.md "Rules"`, "", "1", []string{"consts compares only the constants of a copy the user ruled, and this marker cites no ruling"}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if !strings.Contains(constsCopy, tc.from) {
				t.Fatalf("fixture lacks %q", tc.from)
			}
			repo(t, map[string]string{"go.mod": goMod, "a/a.go": constsSrc, "b/b.go": strings.Replace(constsCopy, tc.from, tc.to, 1)})
			got := checkWith(t, ruledConfig(t), "b/b.go")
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

const constsCopyTS = `// copy-of: src/owner.ts consts ruled: .kiro/steering/x.md "Rules"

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
		{"a let made constant", "let counter = 5", "const counter = 0", "1", []string{"the copy adds the constant counter (line 5)"}},
		{"none kept", "const LIMIT = 3;\nexport const STALE = \"@cplieger/ui: stale pass\";\n", "", "1", []string{"the copy keeps none of the constants of the source src/owner.ts"}},
		{"without ruled", ` ruled: .kiro/steering/x.md "Rules"`, "", "1", []string{"consts compares only the constants of a copy the user ruled"}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if !strings.Contains(constsCopyTS, tc.from) {
				t.Fatalf("fixture lacks %q", tc.from)
			}
			repo(t, map[string]string{"package.json": pkgJSON, "src/owner.ts": constsSrcTS, "src/legacy/owner.ts": strings.Replace(constsCopyTS, tc.from, tc.to, 1)})
			got := checkWith(t, ruledConfig(t), "src/legacy/owner.ts")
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
		"go.mod": goMod, "radarr/options.go": radarr,
		"sonarr/options.go": strings.Replace(sonarr, "radarr/options.go", `radarr/options.go ruled: .kiro/steering/x.md "Rules"`, 1),
	})
	wantNone(t, checkWith(t, ruledConfig(t), "sonarr/options.go"))
}
