// Command go-zip-check reads a module's committed files as NUL-separated
// paths on stdin, relative to the working directory, which is the module's
// root, and prints "<path>: <reason>" for each one the module zip that go
// builds from a tag refuses or leaves out, so the published module would
// differ from the commit: an invalid or colliding name, a size over go's
// limits, a symbolic link or another irregular file. Another module's files
// and vendored packages are not reported, since no module zip carries them.
// It exits 1 when it printed a file, and 2 when it cannot read one.
package main

import (
	"bufio"
	"bytes"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path/filepath"
	"strconv"
	"unicode"

	"golang.org/x/mod/zip"
)

type file string

func (f file) Path() string                 { return string(f) }
func (f file) Lstat() (fs.FileInfo, error)  { return os.Lstat(filepath.FromSlash(string(f))) }
func (f file) Open() (io.ReadCloser, error) { return os.Open(filepath.FromSlash(string(f))) }

func main() {
	found, err := run(os.Stdin, os.Stdout)
	if err != nil {
		fmt.Fprintln(os.Stderr, "go-zip-check:", err)
		os.Exit(2)
	}
	if found {
		os.Exit(1)
	}
}

func run(in io.Reader, out io.Writer) (bool, error) {
	data, err := io.ReadAll(in)
	if err != nil {
		return false, err
	}
	var files []zip.File
	for p := range bytes.SplitSeq(data, []byte{0}) {
		if len(p) == 0 {
			continue
		}
		f := file(p)
		// zip.CheckFiles reports a file it cannot stat as invalid; that is a
		// failed read, not an answer.
		if _, err := f.Lstat(); err != nil {
			return false, err
		}
		files = append(files, f)
	}
	cf, _ := zip.CheckFiles(files)
	w := bufio.NewWriter(out)
	n := 0
	for _, fe := range cf.Invalid {
		fmt.Fprintln(w, printable(fe.Error()))
		n++
	}
	for _, fe := range cf.Omitted {
		if dropped(fe.Err) {
			fmt.Fprintln(w, printable(fe.Error()))
			n++
		}
	}
	if cf.SizeError != nil {
		fmt.Fprintln(w, printable(cf.SizeError.Error()))
		n++
	}
	return n > 0, w.Flush()
}

// dropped reports whether CheckFiles omitted a file for what it is, a link or
// another irregular file, rather than for where it lies. x/mod's reasons are
// unexported errors, so they are told apart by text.
func dropped(err error) bool {
	switch err.Error() {
	case "file is a symbolic link", "not a regular file":
		return true
	}
	return false
}

// printable quotes a line holding a character a log would act on or hide.
func printable(s string) string {
	for _, r := range s {
		if !unicode.IsPrint(r) {
			return strconv.Quote(s)
		}
	}
	return s
}
