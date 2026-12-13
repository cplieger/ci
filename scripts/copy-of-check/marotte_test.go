package main

import (
	"io/fs"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
)

// testdata/marotte holds marotte's markers as its chore/copy-of-markers
// branch (b81e1bad5) writes them: each legacy-ui file reduced to its imports
// and top-level constants, tabs-drag.ts cut after the last marked declaration,
// and the lockfile reduced to the two packages the markers name. It pins the
// verdict on the real npm registry: @cplieger/ui pins 1.3.0-dev.93, where
// src/primitives/ is gone, so 1.2.0-dev.7 is the fork point, and
// web-terminal-ui's pin equals the tab-drag markers' version.

// marotteRules rules both copies, as marotte's cited section must.
const marotteRules = "# marotte client\n\n## Module rules\n\n" +
	"- The copies stay until the user lifts it (user): `static-src/legacy-ui/` and `static-src/tabs-drag.ts`.\n"

// marotteKeepsNone are the legacy-ui copies that keep no constant of their
// source, so their consts markers compare nothing.
var marotteKeepsNone = []string{
	"static-src/legacy-ui/dialog.ts", "static-src/legacy-ui/disclosure.ts", "static-src/legacy-ui/modal.ts",
	"static-src/legacy-ui/popup.ts", "static-src/legacy-ui/roving-focus.ts", "static-src/legacy-ui/skeleton.ts",
	"static-src/legacy-ui/toast/view.ts", "static-src/legacy-ui/tooltip.ts",
}

func needNetwork(t *testing.T) {
	t.Helper()
	prerequisite(t, os.Getenv("COPY_OF_NETWORK") != "1", "set COPY_OF_NETWORK=1 to read the real npm registry")
}

// marotteFixture reads testdata/marotte, applies edit to it, writes it as
// the working repository and returns the copies its markers mark.
func marotteFixture(t *testing.T, edit func(map[string]string)) (all []string) {
	t.Helper()
	files := map[string]string{}
	err := filepath.WalkDir(filepath.Join("testdata", "marotte"), func(p string, d fs.DirEntry, err error) error {
		if err != nil || d.IsDir() {
			return err
		}
		data, err := os.ReadFile(p)
		if err != nil {
			return err
		}
		rel, _ := filepath.Rel(filepath.Join("testdata", "marotte"), p)
		files[filepath.ToSlash(rel)] = string(data)
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
	if edit != nil {
		edit(files)
	}
	for p := range files {
		if strings.HasSuffix(p, ".ts") {
			all = append(all, p)
		}
	}
	slices.Sort(all)
	repo(t, files)
	return all
}

func marotteConfig(t *testing.T) config {
	t.Helper()
	cfg := ruledBase(t, map[string]map[string]string{".kiro": {"steering/marotte-client.md": marotteRules}})
	cfg.npmRegistry = "https://registry.npmjs.org"
	return cfg
}

func replaceOnce(t *testing.T, files map[string]string, path, from, to string) {
	t.Helper()
	if strings.Count(files[path], from) != 1 {
		t.Fatalf("%s holds %q %d times, want once", path, from, strings.Count(files[path], from))
	}
	files[path] = strings.Replace(files[path], from, to, 1)
}

// wantRefusals asserts the refusals are exactly want, each a path, a line
// and a part of its text.
func wantRefusals(t *testing.T, got []string, want [][3]string) {
	t.Helper()
	if len(got) != len(want) {
		t.Fatalf("want %d refusals, got %d:\n%s", len(want), len(got), strings.Join(got, "\n"))
	}
	for i, w := range want {
		f := strings.Split(got[i], "\t")
		if len(f) != 3 || f[0] != w[0] || f[1] != w[1] || !strings.Contains(f[2], w[2]) {
			t.Errorf("refusal %d is %q, want %s:%s holding %q", i, got[i], w[0], w[1], w[2])
		}
	}
}

func TestMarotte(t *testing.T) {
	needTS(t)
	needNetwork(t)
	cfg := marotteConfig(t)

	t.Run("as marked", func(t *testing.T) {
		all := marotteFixture(t, nil)
		var keeps []string
		for _, p := range all {
			if !slices.Contains(marotteKeepsNone, p) {
				keeps = append(keeps, p)
			}
		}
		if len(keeps) != 15 {
			t.Fatalf("want 14 legacy-ui copies keeping a constant and tabs-drag.ts, got %q", keeps)
		}
		wantNone(t, checkWith(t, cfg, keeps...))
	})

	t.Run("keeps no constant", func(t *testing.T) {
		marotteFixture(t, nil)
		got := checkWith(t, cfg, marotteKeepsNone...)
		want := make([][3]string, len(marotteKeepsNone))
		for i, p := range marotteKeepsNone {
			src := "@cplieger/ui@1.2.0-dev.7/src/primitives/" + strings.TrimPrefix(p, "static-src/legacy-ui/")
			want[i] = [3]string{p, "1", "the copy keeps none of the constants of the source " + src + ", so consts compares nothing"}
		}
		wantRefusals(t, got, want)
	})

	// Before the markers, marotte's dev (2f82302f1) branded STALE's text, kept
	// the added constant asked in ask.ts and wrote the tab drags' slop as
	// context-hold.ts's TOUCH_SLOP_PX.
	t.Run("before the edits", func(t *testing.T) {
		marotteFixture(t, func(f map[string]string) {
			replaceOnce(t, f, "static-src/legacy-ui/owner.ts", `"@cplieger/ui: stale pass"`, `"legacy-ui: stale pass"`)
			f["static-src/legacy-ui/ask.ts"] += "/** The `asksClosed` checks waiting, run again when a question goes live. */\nconst asked = new Set<() => void>();\n"
			replaceOnce(t, f, "static-src/tabs-drag.ts", "TOUCH_DRAG: DragActivation = { holdMs: 150, slopPx: 8 }", "TOUCH_DRAG: DragActivation = { holdMs: 150, slopPx: TOUCH_SLOP_PX }")
			replaceOnce(t, f, "static-src/tabs-drag.ts", "PEN_DRAG: DragActivation = { holdMs: 150, slopPx: 8 }", "PEN_DRAG: DragActivation = { holdMs: 150, slopPx: TOUCH_SLOP_PX }")
		})
		got := checkWith(t, cfg, "static-src/legacy-ui/ask.ts", "static-src/legacy-ui/owner.ts", "static-src/tabs-drag.ts")
		wantRefusals(t, got, [][3]string{
			{"static-src/legacy-ui/ask.ts", "1", "the copy adds the constant asked (line 11), which the source @cplieger/ui@1.2.0-dev.7/src/primitives/ask.ts does not declare as a constant"},
			{"static-src/legacy-ui/owner.ts", "1", `STALE differs from the source @cplieger/ui@1.2.0-dev.7/src/primitives/owner.ts: copy line 8 "\"legacy-ui: stale pass\""`},
			{"static-src/tabs-drag.ts", "27", `TOUCH_DRAG differs from the source @cplieger/web-terminal-ui@9.1.0-dev.16/src/features/tabs/strip.ts: copy line 28 "TOUCH_SLOP_PX"`},
			{"static-src/tabs-drag.ts", "29", `PEN_DRAG differs from the source @cplieger/web-terminal-ui@9.1.0-dev.16/src/features/tabs/strip.ts: copy line 30 "TOUCH_SLOP_PX"`},
		})
	})

	t.Run("pin bumped", func(t *testing.T) {
		marotteFixture(t, func(f map[string]string) {
			f["static-src/tabs-drag.ts"] = strings.ReplaceAll(f["static-src/tabs-drag.ts"], "web-terminal-ui@9.1.0-dev.16/", "web-terminal-ui@9.1.0-dev.12/")
		})
		got := checkWith(t, cfg, "static-src/tabs-drag.ts")
		if len(got) != 12 {
			t.Fatalf("want a refusal per tab-drag marker, got %d:\n%s", len(got), strings.Join(got, "\n"))
		}
		for _, g := range got {
			if !strings.Contains(g, "static-src/package-lock.json pins @cplieger/web-terminal-ui at 9.1.0-dev.16") ||
				!strings.Contains(g, "set the marker's version to 9.1.0-dev.16") {
				t.Errorf("refusal %q is not the pin", g)
			}
		}
	})
}
