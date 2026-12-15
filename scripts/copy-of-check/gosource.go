package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"go/build"
	"os"
	"os/exec"
	"path"
	"path/filepath"
	"slices"
	"strings"

	"golang.org/x/mod/modfile"
	"golang.org/x/mod/module"
)

// goModule is a downloaded module's directory in the module cache, or why
// it cannot be downloaded.
type goModule struct {
	dir, why string
}

// goSource reads a Go source from its module, which the go command fetches
// through the job's GOPROXY and verifies against GOSUMDB. With no file, the
// symbol is looked up in the module's root package.
func (c *checker) goSource(lang *language, mod, version, file, symbol string) (fetched, error) {
	label := source{pkg: mod, version: version, file: file}.String()
	gm, err := c.goModule(mod, version)
	if err != nil || gm.why != "" {
		return fetched{why: gm.why}, err
	}
	files := []string{file}
	if file == "" {
		pkg, err := build.Default.ImportDir(gm.dir, 0)
		if err != nil {
			_, none := errors.AsType[*build.NoGoError](err)
			return fetched{gone: none, why: fmt.Sprintf("the module root of %s holds no Go package to look %s up in (%v); name the file that declares it as %s/<file>",
				label, symbol, err, label)}, nil
		}
		files = slices.Sorted(slices.Values(append(pkg.GoFiles, pkg.CgoFiles...)))
	}
	return c.goLookup(lang, gm.dir, label, mod+"@"+version, files, symbol)
}

// goLookup reads files of the module at dir, the first one for a whole-file
// source, or the first declaring symbol.
func (c *checker) goLookup(lang *language, dir, label, at string, files []string, symbol string) (fetched, error) {
	for _, f := range files {
		data, err := os.ReadFile(filepath.Join(dir, filepath.FromSlash(f)))
		if notExist(err) {
			return fetched{gone: true, why: fmt.Sprintf("the source %s does not exist in %s; fix the file, which is relative to the module root", label, at)}, nil
		}
		name := at + "/" + f
		var u *unit
		if err == nil {
			u, err = c.parseRemote(lang, name, data)
		}
		if err != nil {
			return fetched{why: unreadable(label, name, lang, err)}, nil
		}
		if symbol == "" {
			return fetched{u: u}, nil
		}
		if _, ok := u.decls[symbol]; ok {
			return fetched{u: u, name: symbol}, nil
		}
	}
	return fetched{gone: true, why: fmt.Sprintf("the source %s declares no %s; fix the symbol or the source", label, symbol)}, nil
}

func (c *checker) goModule(mod, version string) (goModule, error) {
	key := mod + "@" + version
	if gm, ok := c.goMods[key]; ok {
		return gm, nil
	}
	gm, err := goDownload(key)
	if err == nil {
		c.goMods[key] = gm
	}
	return gm, err
}

// goDownload runs go mod download in an empty directory, so no go.mod or
// go.work of the repository changes what it fetches.
func goDownload(key string) (goModule, error) {
	gobin, err := exec.LookPath("go")
	if err != nil {
		return goModule{}, &setupError{fmt.Errorf("a marker names the Go module %s and go is not installed: %w", key, err)}
	}
	tmp, err := os.MkdirTemp("", "copy-of-go-*")
	if err != nil {
		return goModule{}, err
	}
	defer os.RemoveAll(tmp)
	// The job timeout bounds the download.
	cmd := exec.CommandContext(context.Background(), gobin, "mod", "download", "-json", key)
	cmd.Dir = tmp
	cmd.Env = append(os.Environ(), "GOWORK=off", "GOFLAGS=-mod=mod")
	var stdout bytes.Buffer
	stderr := &capped{max: 64 << 10}
	cmd.Stdout, cmd.Stderr = &stdout, stderr
	runErr := cmd.Run()
	var info struct{ Dir, Error string }
	if err := json.Unmarshal(stdout.Bytes(), &info); err != nil {
		return goModule{}, &setupError{fmt.Errorf("go mod download %s printed no module (%w): %s", key, errors.Join(runErr, err), strings.TrimSpace(stderr.String()))}
	}
	switch {
	case info.Error != "":
		return goModule{why: fmt.Sprintf("the source module %s cannot be fetched (%s); fix the module path or version, or rerun once the proxy answers",
			key, oneLine(info.Error))}, nil
	case runErr != nil || info.Dir == "":
		return goModule{}, &setupError{fmt.Errorf("go mod download %s: %w: %s", key, runErr, strings.TrimSpace(stderr.String()))}
	}
	return goModule{dir: info.Dir}, nil
}

// goPin returns the version the go.mod nearest copyPath requires mod at.
func goPin(_ *checker, copyPath, mod string) (pins []string, lock, why string) {
	root, _, ok := moduleRoot(copyPath, []string{"go.mod"})
	if !ok {
		return nil, "", ""
	}
	lock = path.Join(root, "go.mod")
	data, err := os.ReadFile(lock)
	if err != nil {
		return nil, lock, fmt.Sprintf("%s cannot be read to find the pin of %s (%v); fix it", lock, mod, err)
	}
	f, err := modfile.Parse(lock, data, nil)
	if err != nil {
		return nil, lock, fmt.Sprintf("%s does not parse, so the pin of %s is unknown (%s); fix it", lock, mod, oneLine(err.Error()))
	}
	for _, r := range f.Require {
		if r.Mod.Path == mod {
			pins = append(pins, r.Mod.Version)
		}
	}
	pins, why = replaced(f.Replace, mod, pins, lock)
	return pins, lock, why
}

// replaced returns pins as the build uses them under go.mod's replaces, or
// why a replacement is not a version of mod this check can fetch. As the go
// command does, each pin takes its version-specific replace, else the
// versionless one, and the result is not looked up again.
func replaced(replaces []*modfile.Replace, mod string, pins []string, lock string) (used []string, why string) {
	byOld := map[string]module.Version{}
	for _, r := range replaces {
		if r.Old.Path != mod {
			continue
		}
		if prev, dup := byOld[r.Old.Version]; dup && prev != r.New {
			return nil, fmt.Sprintf("%s replaces %s twice, with %s and %s, which the go command refuses; keep one",
				lock, strings.TrimSpace(mod+" "+r.Old.Version), strings.TrimSpace(prev.Path+" "+prev.Version), strings.TrimSpace(r.New.Path+" "+r.New.Version))
		}
		byOld[r.Old.Version] = r.New
	}
	for _, v := range pins {
		to, ok := byOld[v]
		if !ok {
			to, ok = byOld[""]
		}
		switch {
		case !ok:
			to.Version = v
		case to.Path != mod || to.Version == "":
			return nil, fmt.Sprintf("%s replaces %s with %s, so the version the build uses is not one of %s this check can fetch; name the replacement as the source, or drop the replace",
				lock, mod, strings.TrimSpace(to.Path+" "+to.Version), mod)
		}
		if !slices.Contains(used, to.Version) {
			used = append(used, to.Version)
		}
	}
	return used, ""
}

// oneLine joins a multi-line tool message so a refusal stays one line.
func oneLine(s string) string {
	return strings.Join(strings.Fields(s), " ")
}
