package main

import (
	"bytes"
	"strings"
	"testing"
)

const pkgJSON = `{"name": "web", "private": true}` + "\n"

const stripTS = `import { clamp } from "./math";

/** How a drag starts. */
export interface DragActivation {
  holdMs: number;
  slopPx: number;
}

export const TOUCH_DRAG: DragActivation = { holdMs: 150, slopPx: 8 };
export const PEN_DRAG: DragActivation = { holdMs: 150, slopPx: 8 }, MOUSE = 0;

export function settle(x: number): number;
export function settle(x: string): string;
export function settle(x: any) {
  return typeof x === "number" ? clamp(x / 2 / 3, 0) : x.replace(/a\/b}/g, ´${x}´);
}

export interface DragActivation {
  pointer?: string;
}

class Tracker {
  #at = 0;
}

export { Tracker };
`

// tabsTS twins stripTS as marotte's tabs-drag.ts twins the strip: exports
// dropped, comments and layout changed.
const tabsTS = `// copy-of: src/strip.ts

import { clamp } from "./math";

interface DragActivation { holdMs: number; slopPx: number }

const TOUCH_DRAG: DragActivation = {
  holdMs: 150,
  slopPx: 8,
};
const PEN_DRAG: DragActivation = { holdMs: 150, slopPx: 8 }, MOUSE = 0;

function settle(x: number): number;
function settle(x: string): string;
// A string passes through.
function settle(x: any) {
  return typeof x === "number"
    ? clamp(x / 2 / 3, 0)
    : x.replace(/a\/b}/g, ´${x}´);
}

interface DragActivation { pointer?: string }

class Tracker { #at = 0 }
`

func TestTSWholeFileTwin(t *testing.T) {
	needTS(t)
	repo(t, map[string]string{"package.json": pkgJSON, "src/strip.ts": tick(stripTS), "src/tabs.ts": tick(tabsTS)})
	wantNone(t, check(t, "src/tabs.ts"))
}

func TestTSWholeFileDiffers(t *testing.T) {
	needTS(t)
	cases := []struct {
		name, from, to, line string
		parts                []string
	}{
		{"literal", "slopPx: 8,\n", "slopPx: 9,\n", "1", []string{`TOUCH_DRAG differs from the source src/strip.ts: copy line 9 "9" vs source line 9 "8"`}},
		{"second declarator", "MOUSE = 0", "MOUSE = 1", "1", []string{`MOUSE differs`, `copy line 11 "1" vs source line 10 "0"`}},
		{"regular expression", `/a\/b}/g`, `/a\/b]/g`, "1", []string{`settle differs`, `copy line 19 "/a\\/b]/g" vs source line 15 "/a\\/b}/g"`}},
		{"template text", "´${x}´", "´ ${x}´", "1", []string{`settle differs`, "copy line 19 \"` ${\" vs source line 15 \"`${\""}},
		{"overload dropped", "function settle(x: string): string;\n", "", "1", []string{`settle differs`, `copy line 15 "any" vs source line 13 "string"`}},
		{"merged interface dropped", "interface DragActivation { pointer?: string }\n", "", "1", []string{`DragActivation differs`, `line 5 end of DragActivation vs source line 18 "interface"`}},
		{"added name", "class Tracker", "const extra = 1;\nclass Tracker", "1", []string{"the copy declares extra (line 24), which the source src/strip.ts does not"}},
		{"dropped name", "class Tracker { #at = 0 }\n", "", "1", []string{"the source src/strip.ts declares Tracker (line 22), which the copy does not"}},
		{"let for const", "const TOUCH_DRAG", "let TOUCH_DRAG", "1", []string{`copy line 7 "let" vs source line 9 "const"`}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if !strings.Contains(tabsTS, tc.from) {
				t.Fatalf("fixture lacks %q", tc.from)
			}
			repo(t, map[string]string{
				"package.json": pkgJSON, "src/strip.ts": tick(stripTS),
				"src/tabs.ts": tick(strings.Replace(tabsTS, tc.from, tc.to, 1)),
			})
			wantOne(t, check(t, "src/tabs.ts"), "src/tabs.ts", tc.line, tc.parts...)
		})
	}
}

// TestTSDefaultExport pins that an anonymous export default and an export
// assignment compare as the declaration named default.
func TestTSDefaultExport(t *testing.T) {
	needTS(t)
	cases := []struct {
		name, src, copy, part string
	}{
		{"function equal", "export default function (x: number) { return x; }\n", "export default function (x: number) {\n  return x;\n}\n", ""},
		{
			"function differs", "export default function (x: number) { return x; }\n", "export default function (x: number) { return x + 1; }\n",
			`default differs from the source src/a.ts: copy line 3 "+" vs source line 1 "}"`,
		},
		{
			"class differs", "export default class { n = 1 }\n", "export default class { n = 2 }\n",
			`default differs from the source src/a.ts: copy line 3 "2" vs source line 1 "1"`,
		},
		{
			"expression differs", "export default { a: 1 };\n", "export default { a: 2 };\n",
			`default differs from the source src/a.ts: copy line 3 "2" vs source line 1 "1"`,
		},
		{
			"dropped", "export default { a: 1 };\nexport const B = 1;\n", "export const B = 1;\n",
			"the source src/a.ts declares default (line 1), which the copy does not",
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			repo(t, map[string]string{"package.json": pkgJSON, "src/a.ts": tc.src, "src/b.ts": "// copy-of: src/a.ts\n\n" + tc.copy})
			got := check(t, "src/b.ts")
			if tc.part == "" {
				wantNone(t, got)
				return
			}
			wantOne(t, got, "src/b.ts", "1", tc.part)
		})
	}
}

const tabsSymbols = `import { clamp } from "./math";

// copy-of: src/strip.ts TOUCH_DRAG
export const TOUCH_DRAG: DragActivation = { holdMs: 150, slopPx: 8 };

/**
 * Settles a drag.
 */
// copy-of: src/strip.ts settle
function settle(x: number): number;
function settle(x: string): string;
function settle(x: any) {
  return typeof x === "number" ? clamp(x / 2 / 3, 0) : x.replace(/a\/b}/g, ´${x}´);
}

const PEN_DRAG = 1,
  // copy-of: src/strip.ts MOUSE
  MOUSE = 0;

// copy-of: src/strip.ts DragActivation
interface DragActivation {
  holdMs: number;
  slopPx: number;
}
interface DragActivation {
  pointer?: string;
}

export function own(): void {}
`

func TestTSSymbolMarker(t *testing.T) {
	needTS(t)
	files := func(copyText string) map[string]string {
		return map[string]string{"web/jsr.json": `{"name": "@x/web"}`, "web/src/strip.ts": tick(stripTS), "web/src/tabs.ts": tick(copyText)}
	}
	t.Run("equal", func(t *testing.T) {
		repo(t, files(tabsSymbols))
		wantNone(t, check(t, "web/src/tabs.ts"))
	})
	t.Run("overload body differs", func(t *testing.T) {
		repo(t, files(strings.Replace(tabsSymbols, "x / 2 / 3", "x / 3 / 2", 1)))
		wantOne(t, check(t, "web/src/tabs.ts"), "web/src/tabs.ts", "9", `settle differs from the source src/strip.ts: copy line 13 "3" vs source line 15 "2"`)
	})
	t.Run("missing symbol", func(t *testing.T) {
		repo(t, files(strings.Replace(tabsSymbols, "src/strip.ts MOUSE", "src/strip.ts MICE", 1)))
		wantOne(t, check(t, "web/src/tabs.ts"), "web/src/tabs.ts", "17", "copy-of marker does not parse: the marker for MICE sits above MOUSE; move it directly above MICE")
	})
	t.Run("source lacks the symbol", func(t *testing.T) {
		repo(t, map[string]string{
			"web/jsr.json": "{}", "web/src/tabs.ts": tick(tabsSymbols),
			"web/src/strip.ts": strings.Replace(tick(stripTS), "export const TOUCH_DRAG", "export const TOUCH", 1),
		})
		wantOne(t, check(t, "web/src/tabs.ts"), "web/src/tabs.ts", "3", "the source src/strip.ts declares no TOUCH_DRAG; fix the symbol or the source")
	})
}

func TestTSRefusals(t *testing.T) {
	needTS(t)
	cases := []struct {
		name, file, line, part string
	}{
		{"copy does not parse", "// copy-of: src/strip.ts\nlet x = (;\n", "2", "src/tabs.ts does not parse as TypeScript (Expression expected.); fix its syntax"},
		{"missing source", "// copy-of: src/gone.ts\nexport {};\n", "1", "the source src/gone.ts does not exist at src/gone.ts"},
		{"Go source", "// copy-of: src/strip.go\nexport {};\n", "1", `the source path "src/strip.go" is not a TypeScript file`},
		{"bad symbol", "// copy-of: src/strip.ts 9x\nexport {};\n", "1", `"9x" is not a TypeScript declaration name`},
		{"whole file after code", "export {};\n// copy-of: src/strip.ts\nconst a = 1;\n", "2", "a marker naming no symbol compares the whole file"},
		{"trailing comment", "const settle = 1; // copy-of: src/strip.ts settle\n", "1", "sits in no declaration's comment block"},
		{"detached", "export {};\n\n// copy-of: src/strip.ts settle\n\nfunction settle() {}\n", "3", "sits in no declaration's comment block"},
		{"in a body", "function f() {\n  // copy-of: src/strip.ts settle\n  return 1;\n}\n", "2", "sits in no declaration's comment block"},
		{"above a re-export", "const a = 1;\n// copy-of: src/strip.ts a\nexport { a };\n", "2", "sits in no declaration's comment block"},
		{"bad package", "// copy-of: Bad_Pkg@1.0.0/src/x.ts\nexport {};\n", "1", `"Bad_Pkg" is not an npm package name`},
		{"inexact version", "// copy-of: @cplieger/ui@^1.2.0/src/x.ts\nexport {};\n", "1", `"^1.2.0" is not an exact version`},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			repo(t, map[string]string{"package.json": pkgJSON, "src/strip.ts": tick(stripTS), "src/tabs.ts": tc.file})
			wantOne(t, check(t, "src/tabs.ts"), "src/tabs.ts", tc.line, tc.part)
		})
	}
	t.Run("source does not parse", func(t *testing.T) {
		repo(t, map[string]string{"package.json": pkgJSON, "src/strip.ts": "let x = (;\n", "src/tabs.ts": tick(tabsTS)})
		wantOne(t, check(t, "src/tabs.ts"), "src/tabs.ts", "1", "the source src/strip.ts does not parse as TypeScript (src/strip.ts:1: Expression expected.)")
	})
	t.Run("no package root", func(t *testing.T) {
		repo(t, map[string]string{"src/strip.ts": tick(stripTS), "src/tabs.ts": tick(tabsTS)})
		wantOne(t, check(t, "src/tabs.ts"), "src/tabs.ts", "1", "no package.json or jsr.json holds src/tabs.ts")
	})
	t.Run("chained", func(t *testing.T) {
		repo(t, map[string]string{
			"package.json": pkgJSON, "src/strip.ts": tick(stripTS), "src/tabs.ts": tick(tabsTS),
			"src/more.ts": strings.Replace(tick(tabsTS), "src/strip.ts", "src/tabs.ts", 1),
		})
		wantOne(t, check(t, "src/more.ts"), "src/more.ts", "1", "the source src/tabs.ts itself carries a copy-of marker (src/tabs.ts:1)")
	})
	t.Run("Go and TypeScript in one run", func(t *testing.T) {
		repo(t, map[string]string{
			"package.json": pkgJSON, "go.mod": goMod, "src/strip.ts": tick(stripTS), "src/tabs.ts": tick(tabsTS),
			"radarr/options.go": radarr, "sonarr/options.go": sonarr,
		})
		wantNone(t, check(t, "sonarr/options.go", "src/tabs.ts"))
	})
}

// TestTSSetup covers the runs that cannot read TypeScript, which exit 2
// rather than refuse a marker.
func TestTSSetup(t *testing.T) {
	files := map[string]string{"package.json": pkgJSON, "src/strip.ts": tick(stripTS), "src/tabs.ts": tick(tabsTS)}
	cases := []struct {
		name, part string
		cfg        config
		path       string
		node       bool
	}{
		{"no typescript flag", "pass -typescript", config{}, "", false},
		{"no node", "node is not installed", config{typescript: "/nonexistent"}, t.TempDir(), false},
		{"wrong typescript dir", "the TypeScript reader stopped", config{typescript: t.TempDir()}, "", true},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if tc.node {
				needNode(t)
			}
			if tc.path != "" {
				t.Setenv("PATH", tc.path)
			}
			repo(t, files)
			var out bytes.Buffer
			_, err := run(strings.NewReader("src/tabs.ts"), &out, tc.cfg)
			if err == nil || !strings.Contains(err.Error(), tc.part) {
				t.Errorf("run = %v, want an error holding %q", err, tc.part)
			}
			if out.Len() != 0 {
				t.Errorf("printed %q", out.String())
			}
		})
	}
}
