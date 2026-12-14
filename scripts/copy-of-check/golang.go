package main

import (
	"errors"
	"fmt"
	"go/ast"
	"go/parser"
	"go/scanner"
	"go/token"
	"slices"
	"strconv"
	"strings"

	"golang.org/x/mod/module"
	"golang.org/x/mod/semver"
)

var goLang = &language{
	name:   "Go",
	exts:   []string{".go"},
	roots:  []string{"go.mod"},
	parse:  func(_ *checker, p string, data []byte) (*unit, error) { return parseGo(p, data) },
	remote: (*checker).goSource,
	pin:    goPin,
	semver: func(v string) string { return v },
	symbol: func(name string) bool {
		recv, method, ok := strings.Cut(name, ".")
		if !ok {
			return token.IsIdentifier(name)
		}
		return token.IsIdentifier(recv) && token.IsIdentifier(method)
	},
	checkSource: func(pkg, version string) error {
		err := module.Check(pkg, version)
		if err == nil && semver.Canonical(version) != version {
			err = fmt.Errorf("%s@%s: version is not canonical", pkg, version)
		}
		if err != nil {
			return errors.New(strings.TrimSpace(err.Error()) + "; name a module path and its canonical version")
		}
		return nil
	},
}

// tok is one token of a declaration as the compiler reads it.
type tok struct {
	text string
	line int
}

type decl struct {
	name string
	toks []tok
	// consts is what a consts copy compares for a Go constant: its own name,
	// type and value, without the other names of its spec.
	consts []tok
	line   int
	isCons bool
	// blank marks Go's blank identifier, which declares nothing.
	blank bool
}

// constToks returns the tokens a consts copy compares.
func (d *decl) constToks() []tok {
	if d.consts != nil {
		return d.consts
	}
	return d.toks
}

// rawMarker is a marker comment before parsing: header when it precedes the
// code, names holding the declarations whose comment block holds it.
type rawMarker struct {
	text   string
	names  []string
	line   int
	header bool
}

// unit is one parsed file: its markers and its top-level declarations, keyed
// by name in source order.
type unit struct {
	path    string
	decls   map[string]*decl
	markers []rawMarker
	order   []string
	exports []reexport
}

func (u *unit) add(name string, line int, isConst bool, toks []tok) {
	if d, ok := u.decls[name]; ok {
		d.toks = append(d.toks, toks...)
		return
	}
	u.decls[name] = &decl{name: name, line: line, isCons: isConst, toks: slices.Clip(toks)}
	u.order = append(u.order, name)
}

// chain returns the marker in u that makes u a refused source for a copy of
// symbol, or of the whole file when symbol is empty.
func (u *unit) chain(symbol string) (rawMarker, bool) {
	for _, m := range u.markers {
		if symbol == "" || m.header || slices.Contains(m.names, symbol) {
			return m, true
		}
	}
	return rawMarker{}, false
}

func parseGo(p string, data []byte) (*unit, error) {
	fset := token.NewFileSet()
	f, err := parser.ParseFile(fset, p, data, parser.ParseComments|parser.SkipObjectResolution)
	if err != nil {
		return nil, err
	}
	g := goFile{tf: fset.File(f.Pos()), all: scanGo(data), docs: map[*ast.CommentGroup][]string{}}
	u := &unit{path: p, decls: map[string]*decl{}}
	for _, d := range f.Decls {
		g.addDecl(u, d)
	}
	if d, ok := u.decls["_"]; ok {
		d.blank = true
	}
	delete(g.docs, nil)
	for _, cg := range f.Comments {
		for _, cm := range cg.List {
			if markerPrefix.MatchString(cm.Text) {
				u.markers = append(u.markers, rawMarker{
					text:   cm.Text,
					line:   g.tf.Line(cm.Pos()),
					header: cm.End() < f.Package,
					names:  g.docs[cg],
				})
			}
		}
	}
	return u, nil
}

// goFile is a parsed Go file's token stream, with the declaration names each
// doc comment group sits above.
type goFile struct {
	tf   *token.File
	docs map[*ast.CommentGroup][]string
	all  []offTok
}

// span returns the tokens between two positions.
func (g *goFile) span(from, to token.Pos) []tok {
	lo, hi := g.tf.Offset(from), g.tf.Offset(to)
	i, _ := slices.BinarySearchFunc(g.all, lo, func(t offTok, o int) int { return t.off - o })
	j := i
	for j < len(g.all) && g.all[j].off < hi {
		j++
	}
	out := make([]tok, 0, j-i)
	for _, t := range g.all[i:j] {
		out = append(out, t.tok)
	}
	return out
}

func (g *goFile) addDecl(u *unit, d ast.Decl) {
	switch d := d.(type) {
	case *ast.FuncDecl:
		name := funcName(d)
		u.add(name, g.tf.Line(d.Pos()), false, g.span(d.Pos(), d.End()))
		g.docs[d.Doc] = []string{name}
	case *ast.GenDecl:
		if d.Tok != token.IMPORT {
			g.addGen(u, d)
		}
	}
}

func (g *goFile) addGen(u *unit, d *ast.GenDecl) {
	kw := g.span(d.TokPos, d.TokPos+1)
	var group []string
	var rep constRep
	for i, s := range d.Specs {
		names := specNames(s)
		toks := append(slices.Clip(kw), g.span(s.Pos(), s.End())...)
		var own [][]tok
		if vs, ok := s.(*ast.ValueSpec); ok && d.Tok == token.CONST {
			var more []tok
			more, own = rep.next(g, vs, i)
			toks = append(toks, more...)
		}
		for k, n := range names {
			u.add(n, g.tf.Line(s.Pos()), d.Tok == token.CONST, toks)
			if own != nil {
				c := u.decls[n]
				c.consts = append(c.consts, append(slices.Clip(kw), own[k]...)...)
			}
		}
		if doc := specDoc(s); doc != nil {
			g.docs[doc] = names
		}
		group = append(group, names...)
	}
	g.docs[d.Doc] = group
}

// constRep tracks a const group's implicit repetition: a spec with no
// values repeats the type and values of the last spec that has them, so
// those tokens, and the spec's iota when they use it, are what it declares.
type constRep struct {
	typ  ast.Expr
	toks []tok
	vals []ast.Expr
	iota bool
}

// next returns the tokens spec i of the group declares beyond its own text,
// and for each of its names that name's own declaration: the name, the
// type, the value at the name's index, and the spec's iota when that value
// uses it.
func (r *constRep) next(g *goFile, s *ast.ValueSpec, i int) (more []tok, own [][]tok) {
	if len(s.Values) > 0 {
		r.toks = g.span(s.Names[len(s.Names)-1].End(), s.End())
		r.typ, r.vals = s.Type, s.Values
		r.iota = slices.ContainsFunc(s.Values, usesIota)
	} else {
		more = slices.Clip(r.toks)
	}
	place := tok{text: "(iota " + strconv.Itoa(i) + ")", line: g.tf.Line(s.Pos())}
	if r.iota {
		more = append(more, place)
	}
	own = make([][]tok, len(s.Names))
	for k, n := range s.Names {
		t := g.span(n.Pos(), n.End())
		if r.typ != nil {
			t = append(t, g.span(r.typ.Pos(), r.typ.End())...)
		}
		if k < len(r.vals) {
			v := r.vals[k]
			t = append(t, tok{text: "=", line: g.tf.Line(v.Pos())})
			t = append(t, g.span(v.Pos(), v.End())...)
			if usesIota(v) {
				t = append(t, place)
			}
		}
		own[k] = t
	}
	return more, own
}

func usesIota(e ast.Expr) bool {
	found := false
	ast.Inspect(e, func(n ast.Node) bool {
		if id, ok := n.(*ast.Ident); ok && id.Name == "iota" {
			found = true
		}
		return !found
	})
	return found
}

type offTok struct {
	tok
	off int
}

// scanGo returns data's tokens without comments. An automatic semicolon reads
// as an explicit one, and an optional semicolon or comma before a closing
// bracket is dropped, so a line break gofmt lays out compares equal.
func scanGo(data []byte) []offTok {
	fset := token.NewFileSet()
	tf := fset.AddFile("", -1, len(data))
	var s scanner.Scanner
	s.Init(tf, data, nil, 0)
	var out []offTok
	for {
		pos, t, lit := s.Scan()
		if t == token.EOF {
			return out
		}
		text := lit
		if t == token.SEMICOLON || lit == "" {
			text = t.String()
		}
		if (t == token.RPAREN || t == token.RBRACE) && len(out) > 0 && out[len(out)-1].text == ";" {
			out = out[:len(out)-1]
		}
		if (t == token.RPAREN || t == token.RBRACE || t == token.RBRACK) && len(out) > 0 && out[len(out)-1].text == "," {
			out = out[:len(out)-1]
		}
		out = append(out, offTok{text: text, line: tf.Line(pos), off: tf.Offset(pos)})
	}
}

// funcName names a method Recv.Method after its receiver's base type.
func funcName(d *ast.FuncDecl) string {
	if d.Recv == nil || len(d.Recv.List) == 0 {
		return d.Name.Name
	}
	t := d.Recv.List[0].Type
	for {
		switch x := t.(type) {
		case *ast.StarExpr:
			t = x.X
		case *ast.IndexExpr:
			t = x.X
		case *ast.IndexListExpr:
			t = x.X
		case *ast.ParenExpr:
			t = x.X
		case *ast.Ident:
			return x.Name + "." + d.Name.Name
		default:
			return d.Name.Name
		}
	}
}

func specNames(s ast.Spec) []string {
	switch s := s.(type) {
	case *ast.TypeSpec:
		return []string{s.Name.Name}
	case *ast.ValueSpec:
		var names []string
		for _, n := range s.Names {
			names = append(names, n.Name)
		}
		return names
	}
	return nil
}

func specDoc(s ast.Spec) *ast.CommentGroup {
	switch s := s.(type) {
	case *ast.TypeSpec:
		return s.Doc
	case *ast.ValueSpec:
		return s.Doc
	}
	return nil
}

// syntaxError reports the first error's line and message when err is a
// parse failure.
func syntaxError(err error) (line int, msg string, ok bool) {
	var list scanner.ErrorList
	if errors.As(err, &list) && len(list) > 0 {
		return list[0].Pos.Line, list[0].Msg, true
	}
	if pe, ok := errors.AsType[*parseError](err); ok {
		return pe.line, pe.msg, true
	}
	return 0, "", false
}
