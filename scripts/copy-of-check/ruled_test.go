package main

import (
	"bytes"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

const testOwner = "acme"

// rulesDoc rules every copy the consts and ruled twin tests keep.
const rulesDoc = "# X\n\n## Rules\n\n- The copies stay (user): `b/`, `src/legacy/` and `sonarr/options.go`.\n"

// ruledBase serves repos, each a map of file to text, as bare repositories
// at <base>/acme/<repo>.git, and returns testConfig reading them as owner
// acme. Each allows filtered clones, so the check's blob-less clone fetches
// the document it reads lazily, as it does from GitHub.
func ruledBase(t *testing.T, repos map[string]map[string]string) config {
	t.Helper()
	base := t.TempDir()
	for name, files := range repos {
		work := t.TempDir()
		writeTree(t, work, files)
		bare := filepath.Join(base, testOwner, name+".git")
		for _, args := range [][]string{
			{"-C", work, "init", "-q", "-b", "main"},
			{"-C", work, "add", "-A"},
			{"-C", work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x"},
			{"clone", "-q", "--bare", work, bare},
			{"-C", bare, "config", "uploadpack.allowFilter", "true"},
		} {
			cmd := exec.Command("git", args...)
			cmd.Env = append(os.Environ(), "GIT_CONFIG_GLOBAL="+os.DevNull, "GIT_CONFIG_NOSYSTEM=1")
			if out, err := cmd.CombinedOutput(); err != nil {
				t.Fatalf("git %v: %v\n%s", args, err, out)
			}
		}
	}
	cfg := testConfig
	cfg.gitBase, cfg.owner = "file://"+filepath.ToSlash(base), testOwner
	return cfg
}

func ruledConfig(t *testing.T) config {
	t.Helper()
	return ruledBase(t, map[string]map[string]string{".kiro": {"steering/x.md": rulesDoc}})
}

const ruledSrc = "package a\n\nconst Slop = 8\n"

func ruledCopy(cite string) string {
	return "// copy-of: a/a.go consts ruled: " + cite + "\npackage b\n\nconst Slop = 8\n"
}

func TestRuled(t *testing.T) {
	const cite = `.kiro/steering/x.md "Rules"`
	cases := []struct {
		name, doc, cite string
		parts           []string
	}{
		{"file path", "## Rules\n\n- Keep b/b.go (user).\n", cite, nil},
		{"directory", "## Rules\n\n- Keep `b/` (user).\n", cite, nil},
		{"ancestor directory", "## Rules\n\n- (user) \"b/\", for now.\n", cite, nil},
		{"closing hashes", "## Rules ##\n\n(user): b/b.go.\n", cite, nil},
		{"in a subsection", "## Rules\n\nIntro.\n\n### Detail\n\n- b/b.go (user)\n", cite, nil},
		{"second section of the name", "# A\n\n## Rules\n\nNone.\n\n# B\n\n## Rules\n\n- (user) b/b.go\n", cite, nil},
		{"another repository", "", `docs/rules/r.md "Rules"`, nil},
		{"missing doc", rulesDoc, `.kiro/steering/y.md "Rules"`, []string{".kiro has no steering/y.md on its default branch, so the ruling it held was lifted or the citation is wrong"}},
		{"doc is a directory", rulesDoc, `.kiro/steering "Rules"`, []string{".kiro/steering is not a file on the default branch of .kiro"}},
		{"missing section", "## Other\n\n- b/b.go (user)\n", cite, []string{`.kiro/steering/x.md has no section "Rules", so the ruling it held was lifted or the citation is wrong; fix the citation, or share the code and delete the copy`}},
		{"section in a fence", "```md\n## Rules\n\n- b/b.go (user)\n```\n", cite, []string{`has no section "Rules"`}},
		{"section in a tilde fence", "~~~\n## Rules\n~~~~\n- b/b.go (user)\n", cite, []string{`has no section "Rules"`}},
		{"heading after a closed fence", "```\nx\n```\n\n## Rules\n\n- b/b.go (user)\n", cite, nil},
		{"no user line", "## Rules\n\n- Keep b/b.go.\n", cite, []string{`the section "Rules" of .kiro/steering/x.md has no (user) line, so it records no ruling of the user's`}},
		{"user line names another file", "## Rules\n\n- Keep b/c.go (user).\n- b/b.go stays.\n", cite, []string{`no (user) line in the section "Rules" of .kiro/steering/x.md names b/b.go or a directory holding it (written with a trailing /)`}},
		{"user line after the section", "## Rules\n\n- (user) keep a/.\n\n## Next\n\n- b/b.go (user)\n", cite, []string{"no (user) line in the section"}},
		{"user line after a higher heading", "## Rules\n\nx (user)\n\n# Top\n\n- b/b.go (user)\n", cite, []string{"no (user) line in the section"}},
		{"longer file name", "## Rules\n\n- b/b.go.bak (user)\n", cite, []string{"no (user) line"}},
		{"path inside another", "## Rules\n\n- xb/b.go and x/b/ (user)\n", cite, []string{"no (user) line"}},
		{"directory without slash", "## Rules\n\n- b (user)\n", cite, []string{"no (user) line"}},
		{"file in the directory", "## Rules\n\n- b/c/ (user)\n", cite, []string{"no (user) line"}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			cfg := ruledBase(t, map[string]map[string]string{
				".kiro": {"steering/x.md": tc.doc, "steering/z.md": "z\n"},
				"docs":  {"rules/r.md": "## Rules\n\n(user) b/\n"},
			})
			repo(t, map[string]string{"go.mod": goMod, "a/a.go": ruledSrc, "b/b.go": ruledCopy(tc.cite)})
			got := checkWith(t, cfg, "b/b.go")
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
	cfg := ruledBase(t, map[string]map[string]string{".kiro": {"steering/x.md": "## Other\n"}})
	repo(t, map[string]string{
		"go.mod": goMod, "a/a.go": ruledSrc, "b/b.go": ruledCopy(`.kiro/steering/x.md "Rules"`),
		"c/c.go": "// copy-of: gone.go ruled: .kiro/steering/x.md \"Rules\"\npackage c\n",
	})
	got := checkWith(t, cfg, "b/b.go", "c/c.go")
	if len(got) != 2 || !strings.HasPrefix(got[0], "b/b.go\t1\t") || !strings.HasPrefix(got[1], "c/c.go\t1\t") {
		t.Fatalf("got %q", got)
	}
	for _, g := range got {
		if !strings.Contains(g, `has no section "Rules"`) {
			t.Errorf("refusal %q is not the lifted ruling", g)
		}
	}
}

func TestRuledUnreachable(t *testing.T) {
	cfg := ruledConfig(t)
	cfg.owner = "nobody"
	repo(t, map[string]string{
		"go.mod": goMod, "a/a.go": ruledSrc, "b/b.go": ruledCopy(`.kiro/steering/x.md "Rules"`),
		"b/c.go": ruledCopy(`.kiro/steering/x.md "Rules"`),
	})
	got := checkWith(t, cfg, "b/b.go", "b/c.go")
	if len(got) != 2 {
		t.Fatalf("want a refusal per citing marker, got %q", got)
	}
	for _, g := range got {
		if !strings.Contains(g, "the ruling's repository "+cfg.gitBase+"/nobody/.kiro.git cannot be cloned (") ||
			!strings.Contains(g, "fix the citation's repository, or rerun once the forge answers") {
			t.Errorf("refusal %q is not the clone failure", g)
		}
	}
}

func TestRuledOwner(t *testing.T) {
	for _, owner := range []string{"", "a/b", "-x"} {
		t.Run("owner "+owner, func(t *testing.T) {
			cfg := ruledConfig(t)
			cfg.owner = owner
			repo(t, map[string]string{"go.mod": goMod, "a/a.go": ruledSrc, "b/b.go": ruledCopy(`.kiro/steering/x.md "Rules"`)})
			var out bytes.Buffer
			_, err := run(strings.NewReader("b/b.go"), &out, cfg)
			if _, ok := errors.AsType[*setupError](err); !ok || !strings.Contains(err.Error(), "GITHUB_REPOSITORY_OWNER") {
				t.Errorf("run = %v, want a setup error naming GITHUB_REPOSITORY_OWNER", err)
			}
			if out.Len() != 0 {
				t.Errorf("printed %q", out.String())
			}
		})
	}
	t.Run("no ruled marker", func(t *testing.T) {
		cfg := testConfig
		cfg.owner = ""
		repo(t, map[string]string{"go.mod": goMod, "a/a.go": ruledSrc, "b/b.go": "// copy-of: a/a.go\npackage a\n\nconst Slop = 8\n"})
		wantNone(t, checkWith(t, cfg, "b/b.go"))
	})
}

func TestRuledNoGit(t *testing.T) {
	cfg := ruledConfig(t)
	repo(t, map[string]string{"go.mod": goMod, "a/a.go": ruledSrc, "b/b.go": ruledCopy(`.kiro/steering/x.md "Rules"`)})
	t.Setenv("PATH", t.TempDir())
	_, err := run(strings.NewReader("b/b.go"), &bytes.Buffer{}, cfg)
	if _, ok := errors.AsType[*setupError](err); !ok || !strings.Contains(err.Error(), "git is not installed") {
		t.Errorf("run = %v, want a setup error naming git", err)
	}
}

// TestRuledCleanup pins that the clone is removed once the check is done.
func TestRuledCleanup(t *testing.T) {
	cfg := ruledConfig(t)
	t.Setenv("TMPDIR", t.TempDir())
	repo(t, map[string]string{"go.mod": goMod, "a/a.go": ruledSrc, "b/b.go": ruledCopy(`.kiro/steering/x.md "Rules"`)})
	wantNone(t, checkWith(t, cfg, "b/b.go"))
	left, err := os.ReadDir(os.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	if len(left) != 0 {
		t.Errorf("left %v in the temp dir", left)
	}
}
