package main

import (
	"bytes"
	"cmp"
	"context"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path"
	"regexp"
	"strings"
)

var ownerName = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9-]*$`)

// ruledRepo is a shallow clone of a repository a ruled: citation names, or
// why it cannot be cloned.
type ruledRepo struct {
	dir, url, why string
}

// ruledDoc is a cited document's text, or why it cannot be read.
type ruledDoc struct {
	text, why string
}

// ruling says why the citation of the copy at copyPath does not resolve:
// the section it cites must hold a (user) line naming copyPath or a
// directory holding it. err is a failure of the check itself.
func (c *checker) ruling(copyPath string, ct *citation) (string, error) {
	doc, err := c.ruledDoc(ct)
	if err != nil || doc.why != "" {
		return doc.why, err
	}
	where := fmt.Sprintf("the section %q of %s/%s", ct.section, ct.repo, ct.doc)
	lines, ok := section(doc.text, ct.section)
	if !ok {
		return fmt.Sprintf("%s/%s has no section %q, so the ruling it held was lifted or the citation is wrong; fix the citation, or share the code and delete the copy",
			ct.repo, ct.doc, ct.section), nil
	}
	covered := []string{copyPath}
	for d := path.Dir(copyPath); d != "." && d != "/"; d = path.Dir(d) {
		covered = append(covered, d+"/")
	}
	ruled := false
	for _, l := range lines {
		if !strings.Contains(l, "(user)") {
			continue
		}
		ruled = true
		for _, p := range covered {
			if namesPath(l, p) {
				return "", nil
			}
		}
	}
	if !ruled {
		return fmt.Sprintf("%s has no (user) line, so it records no ruling of the user's; cite the section that holds the ruling, or share the code and delete the copy", where), nil
	}
	return fmt.Sprintf("no (user) line in %s names %s or a directory holding it (written with a trailing /); cite the section whose ruling covers this copy, or share the code and delete the copy",
		where, copyPath), nil
}

func (c *checker) ruledDoc(ct *citation) (ruledDoc, error) {
	key := ct.repo + "/" + ct.doc
	if d, ok := c.docs[key]; ok {
		return d, nil
	}
	r, err := c.ruledRepo(ct.repo)
	if err != nil || r.why != "" {
		return ruledDoc{why: r.why}, err
	}
	d, err := readDoc(r, ct)
	if err == nil {
		c.docs[key] = d
	}
	return d, err
}

// readDoc reads the cited document from the clone's default branch; the
// clone holds no blobs, so cat-file fetches the one it reads.
func readDoc(r ruledRepo, ct *citation) (ruledDoc, error) {
	out, why, err := gitRun("-C", r.dir, "ls-tree", "-z", "HEAD", "--", ct.doc)
	if err != nil || why != "" {
		return ruledDoc{why: fmt.Sprintf("the default branch of %s cannot be read (%s); rerun once the forge answers", r.url, why)}, err
	}
	entry, name, _ := strings.Cut(strings.TrimSuffix(out, "\x00"), "\t")
	f := strings.Fields(entry)
	switch {
	case name != ct.doc:
		return ruledDoc{why: fmt.Sprintf("%s has no %s on its default branch, so the ruling it held was lifted or the citation is wrong; fix the citation, or share the code and delete the copy",
			ct.repo, ct.doc)}, nil
	case len(f) != 3 || (f[0] != "100644" && f[0] != "100755"):
		return ruledDoc{why: fmt.Sprintf("%s/%s is not a file on the default branch of %s; cite the document that holds the ruling", ct.repo, ct.doc, ct.repo)}, nil
	}
	text, why, err := gitRun("-C", r.dir, "cat-file", "blob", f[2])
	if err != nil || why != "" {
		return ruledDoc{why: fmt.Sprintf("%s/%s cannot be fetched from %s (%s); rerun once the forge answers", ct.repo, ct.doc, r.url, why)}, err
	}
	return ruledDoc{text: text}, nil
}

// ruledRepo clones repo of the job's owner once per run, anonymously, since
// the repositories rulings live in are public and the job holds no token.
func (c *checker) ruledRepo(repo string) (ruledRepo, error) {
	if r, ok := c.repos[repo]; ok {
		return r, nil
	}
	if !ownerName.MatchString(c.cfg.owner) {
		return ruledRepo{}, &setupError{fmt.Errorf("a marker cites a ruling in %s, and GITHUB_REPOSITORY_OWNER (%q) names no repository owner", repo, c.cfg.owner)}
	}
	dir, err := os.MkdirTemp("", "copy-of-ruled-*")
	if err != nil {
		return ruledRepo{}, err
	}
	c.temps = append(c.temps, dir)
	r := ruledRepo{dir: dir, url: strings.TrimSuffix(c.cfg.gitBase, "/") + "/" + c.cfg.owner + "/" + repo + ".git"}
	_, why, err := gitRun("clone", "--quiet", "--depth", "1", "--filter=blob:none", "--no-checkout", "--", r.url, dir)
	if err != nil {
		return ruledRepo{}, err
	}
	if why != "" {
		r.why = fmt.Sprintf("the ruling's repository %s cannot be cloned (%s); fix the citation's repository, or rerun once the forge answers", r.url, why)
	}
	c.repos[repo] = r
	return r, nil
}

// gitRun runs git with no prompt and no user configuration, so a credential
// helper or url rewrite of the runner's cannot change what is read. why is
// git's message when git fails; err is a git that cannot run.
func gitRun(args ...string) (out, why string, err error) {
	bin, err := exec.LookPath("git")
	if err != nil {
		return "", "", &setupError{fmt.Errorf("a marker cites a ruling and git is not installed: %w", err)}
	}
	// The job timeout bounds the fetch.
	cmd := exec.CommandContext(context.Background(), bin, args...)
	cmd.Env = append(os.Environ(), "GIT_TERMINAL_PROMPT=0", "GIT_CONFIG_GLOBAL="+os.DevNull, "GIT_LITERAL_PATHSPECS=1")
	var stdout bytes.Buffer
	stderr := &capped{max: 64 << 10}
	cmd.Stdout, cmd.Stderr = &stdout, stderr
	if err := cmd.Run(); err != nil {
		if _, exited := errors.AsType[*exec.ExitError](err); !exited {
			return "", "", &setupError{fmt.Errorf("git %s: %w", args[0], err)}
		}
		return "", cmp.Or(oneLine(stderr.String()), err.Error()), nil
	}
	return stdout.String(), "", nil
}

// section returns the lines of every section of doc headed text, each
// running to the next heading of its level or a higher one, and whether
// doc has such a section. Only ATX headings outside fences count, since
// .kiro's markdownlint allows no other (MD003 atx, MD046 fenced).
func section(doc, text string) (lines []string, found bool) {
	var f fenced
	level := 0
	for l := range strings.Lines(doc) {
		l = strings.TrimRight(l, "\r\n")
		if n, t, ok := heading(l); !f.step(l) && ok {
			switch {
			case t == text:
				level, found = n, true
				continue
			case n <= level:
				level = 0
			}
		}
		if level > 0 {
			lines = append(lines, l)
		}
	}
	return lines, found
}

// fenced tracks whether a Markdown line sits inside a fenced code block.
type fenced struct {
	ch byte
	n  int
}

// step reads line l and reports whether it is fenced: a fence line, or a
// line inside a fence.
func (f *fenced) step(l string) bool {
	ch, n, rest := fence(l)
	switch {
	case n == 0:
		return f.n > 0
	case f.n == 0 && (ch == '~' || !strings.Contains(rest, "`")):
		f.ch, f.n = ch, n
	case f.n > 0 && ch == f.ch && n >= f.n && strings.TrimSpace(rest) == "":
		f.n = 0
	}
	return true
}

// fence returns the character, length and rest of a fence line.
func fence(l string) (ch byte, n int, rest string) {
	s := strings.TrimLeft(l, " ")
	if len(l)-len(s) > 3 || s == "" || (s[0] != '`' && s[0] != '~') {
		return 0, 0, ""
	}
	n = len(s) - len(strings.TrimLeft(s, s[:1]))
	if n < 3 {
		return 0, 0, ""
	}
	return s[0], n, s[n:]
}

// heading returns an ATX heading's level and text without its closing #s.
func heading(l string) (level int, text string, ok bool) {
	s := strings.TrimLeft(l, " ")
	if len(l)-len(s) > 3 {
		return 0, "", false
	}
	n := len(s) - len(strings.TrimLeft(s, "#"))
	if n < 1 || n > 6 || (len(s) > n && s[n] != ' ' && s[n] != '\t') {
		return 0, "", false
	}
	t := strings.TrimSpace(s[n:])
	if u := strings.TrimRight(t, "#"); u == "" || strings.HasSuffix(u, " ") || strings.HasSuffix(u, "\t") {
		t = strings.TrimSpace(u)
	}
	return n, t, true
}

// namesPath reports whether l names p whole: no path character runs on
// before it or after it, a sentence's closing period aside.
func namesPath(l, p string) bool {
	for i := 0; ; {
		j := strings.Index(l[i:], p)
		if j < 0 {
			return false
		}
		k := i + j
		rest := l[k+len(p):]
		if (k == 0 || !pathChar(l[k-1])) &&
			(rest == "" || !pathChar(rest[0]) || rest[0] == '.' && (len(rest) == 1 || !pathChar(rest[1]))) {
			return true
		}
		i = k + 1
	}
}

func pathChar(b byte) bool {
	return 'a' <= b && b <= 'z' || 'A' <= b && b <= 'Z' || '0' <= b && b <= '9' || strings.IndexByte("._/-", b) >= 0
}
