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
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"path"
	"slices"
	"strings"

	"golang.org/x/mod/semver"
)

const (
	maxRegistryDoc = 16 << 20
	maxTarball     = 64 << 20
	maxUnpacked    = 256 << 20
)

// npmResult is a fetched package's TypeScript files and package.json, by
// path inside the package, or why it cannot be fetched.
type npmResult struct {
	files map[string][]byte
	why   string
}

// npmSource reads a TypeScript source from the package's registry tarball,
// so no install runs and no consumer dependency is needed. With no file, the
// symbol is looked up from the package's entry.
func (c *checker) npmSource(lang *language, pkg, version, file, symbol string) (fetched, error) {
	p, err := c.npmPackage(pkg, version)
	if err != nil || p.why != "" {
		return fetched{why: p.why}, err
	}
	at := pkg + "@" + version
	if file == "" {
		entry, why := npmEntry(p.files["package.json"], at, symbol)
		if why != "" {
			return fetched{why: why}, nil
		}
		return c.npmResolve(lang, p, at, entry, symbol)
	}
	if _, ok := p.files[file]; !ok {
		return fetched{gone: true, why: fmt.Sprintf("the package %s ships no %s; fix the file, which is relative to the package root", at, file)}, nil
	}
	u, err := c.parseRemote(lang, at+"/"+file, p.files[file])
	if err != nil {
		return fetched{why: unreadable(at+"/"+file, at+"/"+file, lang, err)}, errorIfSetup(err)
	}
	if symbol == "" {
		return fetched{u: u}, nil
	}
	if _, ok := u.decls[symbol]; !ok {
		return fetched{gone: true, why: fmt.Sprintf("the source %s/%s declares no %s; fix the symbol or the source", at, file, symbol)}, nil
	}
	return fetched{u: u, name: symbol}, nil
}

// errorIfSetup keeps only an error that fails the check itself; any other
// is a refusal the caller already worded.
func errorIfSetup(err error) error {
	if _, ok := errors.AsType[*setupError](err); ok {
		return err
	}
	return nil
}

// npmResolve finds the declaration name exports in file, following
// export { name } from and export * from inside the package. When no module
// declares it but an export * from another package might, it says so
// instead of calling the symbol gone.
func (c *checker) npmResolve(lang *language, p npmResult, at, file, name string) (fetched, error) {
	f, external, err := c.npmLookup(lang, p, at, file, name, map[string]bool{})
	if err == nil && f.gone && external != "" {
		return fetched{why: external}, nil
	}
	return f, err
}

// npmLookup is npmResolve's walk; external is the first export * from
// another package it skipped, and seen guards a cycle.
func (c *checker) npmLookup(lang *language, p npmResult, at, file, name string, seen map[string]bool) (f fetched, external string, err error) {
	missing := fetched{gone: true, why: fmt.Sprintf("the package %s exports no %s from its entry; fix the symbol, or name the file that declares it as %s/<file>", at, name, at)}
	key := file + "\x00" + name
	if seen[key] {
		return missing, "", nil
	}
	seen[key] = true
	u, err := c.parseRemote(lang, at+"/"+file, p.files[file])
	if err != nil {
		return fetched{why: unreadable(at+"/"+file, at+"/"+file, lang, err)}, "", errorIfSetup(err)
	}
	if _, ok := u.decls[name]; ok {
		return fetched{u: u, name: name}, "", nil
	}
	if from, orig, ok := namedExport(u.exports, name); ok {
		switch {
		case orig != name:
			return fetched{why: fmt.Sprintf("%s/%s exports %s as a rename of %s, which a copy declaring %s never equals; name the file that declares it as %s/<file> %s",
				at, file, name, orig, name, at, orig)}, "", nil
		case from == "":
			return missing, "", nil
		}
		next, why := npmSpecifier(p, at, file, from)
		if why != "" {
			return fetched{why: why}, "", nil
		}
		return c.npmLookup(lang, p, at, next, name, seen)
	}
	return c.npmStars(lang, p, u, at, file, name, seen, missing)
}

// npmStars follows file's export * statements in order until one declares
// name.
func (c *checker) npmStars(lang *language, p npmResult, u *unit, at, file, name string, seen map[string]bool, missing fetched) (f fetched, external string, err error) {
	for _, ex := range u.exports {
		if ex.Names != nil || ex.From == "" {
			continue
		}
		next, why := npmSpecifier(p, at, file, ex.From)
		switch {
		case !relativeSpec(ex.From):
			external = cmp.Or(external, why)
			continue
		case why != "":
			return fetched{why: why}, "", nil
		}
		f, ext, err := c.npmLookup(lang, p, at, next, name, seen)
		if err != nil || !f.gone {
			return f, "", err
		}
		external = cmp.Or(external, ext)
	}
	return missing, external, nil
}

func relativeSpec(spec string) bool {
	return strings.HasPrefix(spec, "./") || strings.HasPrefix(spec, "../")
}

// namedExport finds the export { orig as name } statement naming name.
func namedExport(exports []reexport, name string) (from, orig string, ok bool) {
	for _, ex := range exports {
		for _, pair := range ex.Names {
			if pair[0] == name {
				return ex.From, pair[1], true
			}
		}
	}
	return "", "", false
}

// npmSpecifier resolves a relative module specifier in file to a TypeScript
// file the package ships, reading a .js specifier as its .ts source, as
// TypeScript's own resolution does.
func npmSpecifier(p npmResult, at, file, spec string) (next, why string) {
	if !relativeSpec(spec) {
		return "", fmt.Sprintf("%s/%s re-exports from %q, another package this check does not follow; name the source as that package's file", at, file, spec)
	}
	base := path.Join(path.Dir(file), spec)
	if !localSlash(base) {
		return "", fmt.Sprintf("%s/%s re-exports from %q, outside the package; name the file that declares the symbol", at, file, spec)
	}
	stem := strings.TrimSuffix(base, path.Ext(base))
	cands := make([]string, 0, 7)
	switch path.Ext(base) {
	case ".js":
		cands = []string{stem + ".ts", stem + ".tsx"}
	case ".jsx":
		cands = []string{stem + ".tsx"}
	case ".mjs":
		cands = []string{stem + ".mts"}
	case ".cjs":
		cands = []string{stem + ".cts"}
	}
	cands = append(cands, base, base+".ts", base+".tsx", base+"/index.ts", base+"/index.tsx")
	for _, f := range cands {
		if _, ok := p.files[f]; ok && isTS(f) {
			return f, ""
		}
	}
	return "", fmt.Sprintf("%s/%s re-exports from %q, which the package ships no TypeScript file for; name the file that declares the symbol", at, file, spec)
}

// npmEntry returns the file the package's "." export names: exports as a
// string, or its import then default condition; else module, else main.
func npmEntry(manifest []byte, at, symbol string) (entry, why string) {
	var pj struct {
		Module  string          `json:"module"`
		Main    string          `json:"main"`
		Exports json.RawMessage `json:"exports"`
	}
	if err := json.Unmarshal(manifest, &pj); err != nil {
		return "", fmt.Sprintf("the package.json of %s does not parse (%v); name the file that declares %s as %s/<file>", at, err, symbol, at)
	}
	entry = cmp.Or(exportTarget(pj.Exports, true), pj.Module, pj.Main)
	entry = strings.TrimPrefix(entry, "./")
	switch {
	case entry == "":
		return "", fmt.Sprintf("the package %s has no entry to look %s up from; name the file that declares it as %s/<file>", at, symbol, at)
	case !localSlash(entry) || !isTS(entry):
		return "", fmt.Sprintf("the entry %q of %s is not a TypeScript file in the package; name the file that declares %s as %s/<file>", entry, at, symbol, at)
	}
	return entry, ""
}

// exportTarget reads an exports value: a string, an object of subpaths whose
// "." it follows when top is set, or an object of conditions.
func exportTarget(raw json.RawMessage, top bool) string {
	var s string
	if json.Unmarshal(raw, &s) == nil {
		return s
	}
	var obj map[string]json.RawMessage
	if json.Unmarshal(raw, &obj) != nil {
		return ""
	}
	if dot, ok := obj["."]; ok && top {
		return exportTarget(dot, false)
	}
	for _, cond := range []string{"import", "default"} {
		if v, ok := obj[cond]; ok {
			if t := exportTarget(v, false); t != "" {
				return t
			}
		}
	}
	return ""
}

func (c *checker) npmPackage(pkg, version string) (npmResult, error) {
	key := pkg + "@" + version
	if p, ok := c.npmPkgs[key]; ok {
		return p, nil
	}
	if c.cfg.npmRegistry == "" {
		return npmResult{}, &setupError{fmt.Errorf("a marker names the npm package %s, so pass -npm-registry", key)}
	}
	p := c.npmFetch(pkg, version)
	c.npmPkgs[key] = p
	return p, nil
}

// npmFetch downloads the version's tarball, verifies it against the
// registry's sha512 integrity, and unpacks its TypeScript files in memory.
func (c *checker) npmFetch(pkg, version string) npmResult {
	at := pkg + "@" + version
	registry := strings.TrimSuffix(c.cfg.npmRegistry, "/")
	escaped := strings.Replace(pkg, "/", "%2F", 1)
	body, status, err := c.get(registry+"/"+escaped+"/"+url.PathEscape(version), maxRegistryDoc)
	switch {
	case err != nil:
		return npmResult{why: fmt.Sprintf("the npm registry cannot be read for %s (%v); rerun once it answers", at, err)}
	case status == http.StatusNotFound:
		return npmResult{why: c.npmMissing(registry, escaped, pkg, version)}
	case status != http.StatusOK:
		return npmResult{why: fmt.Sprintf("the npm registry answered %d for %s; rerun once it answers", status, at)}
	}
	var doc struct {
		Dist struct {
			Tarball   string `json:"tarball"`
			Integrity string `json:"integrity"`
		} `json:"dist"`
	}
	if jerr := json.Unmarshal(body, &doc); jerr != nil || doc.Dist.Tarball == "" {
		return npmResult{why: fmt.Sprintf("the npm registry's document for %s names no tarball (%v); rerun once the registry answers", at, jerr)}
	}
	var sums [][]byte
	for sri := range strings.FieldsSeq(doc.Dist.Integrity) {
		if b64, ok := strings.CutPrefix(sri, "sha512-"); ok {
			if sum, derr := base64.StdEncoding.DecodeString(b64); derr == nil {
				sums = append(sums, sum)
			}
		}
	}
	if len(sums) == 0 {
		return npmResult{why: fmt.Sprintf("the npm registry gives %s no sha512 integrity, so its tarball cannot be verified; name a version published with one", at)}
	}
	tgz, status, err := c.get(doc.Dist.Tarball, maxTarball)
	switch {
	case err != nil:
		return npmResult{why: fmt.Sprintf("the tarball of %s cannot be downloaded (%v); rerun once the registry answers", at, err)}
	case status != http.StatusOK:
		return npmResult{why: fmt.Sprintf("the npm registry answered %d for the tarball of %s; rerun once it answers", status, at)}
	}
	sum := sha512.Sum512(tgz)
	if !slices.ContainsFunc(sums, func(s []byte) bool { return bytes.Equal(s, sum[:]) }) {
		return npmResult{why: fmt.Sprintf("the tarball of %s does not match its sha512 integrity; rerun, and if it persists the registry serves a corrupt or altered tarball", at)}
	}
	files, err := untar(tgz)
	if err != nil {
		return npmResult{why: fmt.Sprintf("the tarball of %s cannot be unpacked (%v); name another version", at, err)}
	}
	return npmResult{files: files}
}

// npmMissing says whether the registry lacks the package or only the version.
func (c *checker) npmMissing(registry, escaped, pkg, version string) string {
	_, status, err := c.get(registry+"/"+escaped, maxRegistryDoc)
	switch {
	case err != nil:
		return fmt.Sprintf("the npm registry has no %s@%s, and cannot be read to say whether %s exists (%v); rerun once it answers", pkg, version, pkg, err)
	case status == http.StatusNotFound:
		return fmt.Sprintf("the npm registry has no package %s; fix the package name", pkg)
	case status != http.StatusOK:
		return fmt.Sprintf("the npm registry has no %s@%s, and answered %d for %s; rerun once it answers", pkg, version, status, pkg)
	}
	return fmt.Sprintf("the npm registry has no version %s of %s; fix the version", version, pkg)
}

// get reads at most limit bytes of u's body, failing rather than truncating.
func (c *checker) get(u string, limit int64) (body []byte, status int, err error) {
	req, err := http.NewRequestWithContext(context.Background(), http.MethodGet, u, http.NoBody)
	if err != nil {
		return nil, 0, err
	}
	resp, err := c.http.Do(req)
	if err != nil {
		return nil, 0, err
	}
	defer resp.Body.Close()
	body, err = io.ReadAll(io.LimitReader(resp.Body, limit+1))
	if err == nil && int64(len(body)) > limit {
		err = fmt.Errorf("the body is over %d bytes", limit)
	}
	return body, resp.StatusCode, err
}

// untar returns the TypeScript files and package.json of an npm tarball by
// path below its top directory, which npm strips whatever its name.
func untar(tgz []byte) (map[string][]byte, error) {
	zr, err := gzip.NewReader(bytes.NewReader(tgz))
	if err != nil {
		return nil, err
	}
	tr := tar.NewReader(&capReader{r: zr, left: maxUnpacked})
	files := map[string][]byte{}
	for {
		h, err := tr.Next()
		if errors.Is(err, io.EOF) {
			return files, nil
		}
		if err != nil {
			return nil, err
		}
		_, name, ok := strings.Cut(h.Name, "/")
		if h.Typeflag != tar.TypeReg || !ok || !localSlash(name) || (name != "package.json" && !isTS(name)) {
			continue
		}
		if files[name], err = io.ReadAll(tr); err != nil {
			return nil, err
		}
	}
}

// capReader fails once more than left bytes are read, where a LimitReader's
// EOF could end the archive early and drop files without an error.
type capReader struct {
	r    io.Reader
	left int64
}

func (c *capReader) Read(b []byte) (int, error) {
	n, err := c.r.Read(b)
	if c.left -= int64(n); c.left < 0 {
		return n, fmt.Errorf("it unpacks to over %d bytes", maxUnpacked)
	}
	return n, err
}

// npmLocks are the lockfiles npm reads, in its order of precedence;
// otherLocks are other package managers', whose pins this check cannot read.
var (
	npmLocks   = []string{"npm-shrinkwrap.json", "package-lock.json"}
	otherLocks = []string{"pnpm-lock.yaml", "yarn.lock", "bun.lock", "bun.lockb", "deno.lock"}
)

// npmPin returns the versions the lockfile nearest copyPath installs pkg at
// as a top-level dependency, an npm alias included.
func npmPin(c *checker, copyPath, pkg string) (pins []string, lock, why string) {
	root, name, ok := moduleRoot(copyPath, slices.Concat(npmLocks, otherLocks))
	if !ok {
		return nil, "", ""
	}
	lock = path.Join(root, name)
	if !slices.Contains(npmLocks, name) {
		return nil, lock, fmt.Sprintf("%s is a lockfile this check cannot read, so the pin of %s is unknown; lock the package with npm (package-lock.json)", lock, pkg)
	}
	data, err := os.ReadFile(lock)
	if err != nil {
		return nil, lock, fmt.Sprintf("%s cannot be read to find the pin of %s (%v); fix it", lock, pkg, err)
	}
	var lf npmLock
	if err := json.Unmarshal(data, &lf); err != nil {
		return nil, lock, fmt.Sprintf("%s does not parse, so the pin of %s is unknown (%v); fix it", lock, pkg, err)
	}
	if lf.Packages == nil {
		return nil, lock, fmt.Sprintf("%s is lockfileVersion %d, which records no packages map, so the pin of %s is unknown; regenerate it with npm 7 or later",
			lock, lf.Version, pkg)
	}
	pins, why = lf.pins(pkg, lock, c.cfg.npmRegistry)
	return pins, lock, why
}

type npmLock struct {
	Packages map[string]struct {
		Name     string `json:"name"`
		Version  string `json:"version"`
		Resolved string `json:"resolved"`
		Link     bool   `json:"link"`
	} `json:"packages"`
	Version int `json:"lockfileVersion"`
}

// pins returns the versions lf installs pkg at as a top-level dependency, or
// why one install is not a release of the registry the check reads.
func (lf *npmLock) pins(pkg, lock, registry string) (pins []string, why string) {
	for key, e := range lf.Packages {
		dir, ok := strings.CutPrefix(key, "node_modules/")
		if !ok || strings.Contains(dir, "/node_modules/") || cmp.Or(e.Name, dir) != pkg {
			continue
		}
		// resolved is not printed: a git URL can carry a credential.
		if e.Link || !fromRegistry(e.Resolved, registry) || e.Version != "" && !semver.IsValid("v"+e.Version) {
			return nil, fmt.Sprintf("%s installs %s from a git, file, link or URL source, not the registry, so the version the build uses is not one this check can fetch; install it from the registry",
				lock, pkg)
		}
		if e.Version != "" && !slices.Contains(pins, e.Version) {
			pins = append(pins, e.Version)
		}
	}
	slices.Sort(pins)
	return pins, ""
}

// fromRegistry reports whether a lock entry's resolved URL is a tarball of
// registry, as npm decides it: the same origin and, below a registry path,
// a path under it. registry.npmjs.org is the host npm writes for whichever
// registry is configured (docs.npmjs.com, package-lock.json "resolved").
func fromRegistry(resolved, registry string) bool {
	if resolved == "" {
		return true
	}
	u, err := url.Parse(resolved)
	if err != nil || u.Scheme != "https" && u.Scheme != "http" {
		return false
	}
	if strings.EqualFold(u.Hostname(), "registry.npmjs.org") {
		return true
	}
	r, err := url.Parse(registry)
	if err != nil || origin(u) != origin(r) {
		return false
	}
	base := strings.TrimSuffix(r.Path, "/") + "/"
	return base == "/" || strings.HasPrefix(u.Path, base)
}

// origin is a URL's scheme, folded host and port, the default port filled in.
func origin(u *url.URL) string {
	port := u.Port()
	if port == "" {
		port = map[string]string{"https": "443", "http": "80"}[u.Scheme]
	}
	return u.Scheme + "://" + strings.ToLower(u.Hostname()) + ":" + port
}
