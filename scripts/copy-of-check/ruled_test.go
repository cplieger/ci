package main

import (
	"strings"
	"testing"
)

// rulesDoc rules every copy the consts and ruled twin tests keep; they cite
// it as rulesCite.
const (
	rulesDoc  = "# X\n\n## Rules\n\n- The copies stay: `b/`, `src/legacy/` and `sonarr/options.go`.\n"
	rulesCite = `docs/rules.md "Rules"`
)

const ruledSrc = "package a\n\nconst Slop = 8\n"

func ruledCopy(cite string) string {
	return "// copy-of: a/a.go consts ruled: " + cite + "\npackage b\n\nconst Slop = 8\n"
}

func TestRuled(t *testing.T) {
	cases := []struct {
		name, doc, cite string
		parts           []string
	}{
		{"file path", "## Rules\n\n- Keep b/b.go.\n", rulesCite, nil},
		{"directory", "## Rules\n\n- Keep `b/`.\n", rulesCite, nil},
		{"ancestor directory", "## Rules\n\n- \"b/\", for now.\n", rulesCite, nil},
		{"closing hashes", "## Rules ##\n\nb/b.go.\n", rulesCite, nil},
		{"in a subsection", "## Rules\n\nIntro.\n\n### Detail\n\n- b/b.go\n", rulesCite, nil},
		{"second section of the name", "# A\n\n## Rules\n\nNone.\n\n# B\n\n## Rules\n\n- b/b.go\n", rulesCite, nil},
		{"doc at the root", "", `RULES.md "Rules"`, nil},
		{"missing file", rulesDoc, `docs/other.md "Rules"`, []string{"ruled: cites docs/other.md, which this repository does not hold, so the ruling it held was lifted or the citation is wrong; fix the citation (the path is relative to the root of the copy's own repository), or share the code and delete the copy"}},
		{"path through a file", rulesDoc, `go.mod/rules.md "Rules"`, []string{"ruled: cites go.mod/rules.md, which this repository does not hold"}},
		{"repository prefix", rulesDoc, `.kiro/steering/x.md "Rules"`, []string{"ruled: cites .kiro/steering/x.md, and this repository has no .kiro; the path is relative to the root of the copy's own repository, with no <repo>/ prefix"}},
		{"doc is a directory", rulesDoc, `docs "Rules"`, []string{"ruled: cites docs, which is not a file; cite the document that records the ruling"}},
		{"missing section", "## Other\n\n- b/b.go\n", rulesCite, []string{`docs/rules.md has no section "Rules", so the ruling it held was lifted or the citation is wrong; fix the citation, or share the code and delete the copy`}},
		{"section in a fence", "```md\n## Rules\n\n- b/b.go\n```\n", rulesCite, []string{`has no section "Rules"`}},
		{"section in a tilde fence", "~~~\n## Rules\n~~~~\n- b/b.go\n", rulesCite, []string{`has no section "Rules"`}},
		{"heading after a closed fence", "```\nx\n```\n\n## Rules\n\n- b/b.go\n", rulesCite, nil},
		{"section names another file", "## Rules\n\n- Keep b/c.go.\n", rulesCite, []string{`the section "Rules" of docs/rules.md names neither b/b.go nor a directory holding it (written with a trailing /); name the copy there, or cite the section that does`}},
		{"path after the section", "## Rules\n\n- Keep a/.\n\n## Next\n\n- b/b.go\n", rulesCite, []string{"names neither b/b.go"}},
		{"path after a higher heading", "## Rules\n\nx\n\n# Top\n\n- b/b.go\n", rulesCite, []string{"names neither b/b.go"}},
		{"longer file name", "## Rules\n\n- b/b.go.bak\n", rulesCite, []string{"names neither"}},
		{"path inside another", "## Rules\n\n- xb/b.go and x/b/\n", rulesCite, []string{"names neither"}},
		{"directory without slash", "## Rules\n\n- b\n", rulesCite, []string{"names neither"}},
		{"file in the directory", "## Rules\n\n- b/c/\n", rulesCite, []string{"names neither"}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			repo(t, map[string]string{
				"go.mod": goMod, "a/a.go": ruledSrc, "b/b.go": ruledCopy(tc.cite),
				"docs/rules.md": tc.doc, "RULES.md": "## Rules\n\nb/\n",
			})
			got := check(t, "b/b.go")
			if tc.parts == nil {
				wantNone(t, got)
				return
			}
			wantOne(t, got, "b/b.go", "1", tc.parts...)
		})
	}
}

// TestRuledLifted pins that a lifted ruling fails a copy still equal to its
// source, and that its refusal comes before the source is read.
func TestRuledLifted(t *testing.T) {
	repo(t, map[string]string{
		"go.mod": goMod, "a/a.go": ruledSrc, "b/b.go": ruledCopy(rulesCite),
		"c/c.go":        "// copy-of: gone.go ruled: " + rulesCite + "\npackage c\n",
		"docs/rules.md": "## Other\n\nb/ c/\n",
	})
	got := check(t, "b/b.go", "c/c.go")
	if len(got) != 2 || !strings.HasPrefix(got[0], "b/b.go\t1\t") || !strings.HasPrefix(got[1], "c/c.go\t1\t") {
		t.Fatalf("got %q", got)
	}
	for _, g := range got {
		if !strings.Contains(g, `has no section "Rules"`) {
			t.Errorf("refusal %q is not the lifted ruling", g)
		}
	}
}
