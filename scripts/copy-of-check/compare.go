package main

import (
	"fmt"
	"strconv"
)

const fixEqual = "make the copy equal to its source, or drop the marker and the copy"

// compareUnits compares two files declaration by declaration: the same names,
// each equal.
func compareUnits(cp, src *unit, label string) string {
	for _, n := range cp.order {
		if _, ok := src.decls[n]; !ok {
			return fmt.Sprintf("the copy declares %s (line %d), which the source %s does not; %s", n, cp.decls[n].line, label, fixEqual)
		}
	}
	for _, n := range src.order {
		if _, ok := cp.decls[n]; !ok {
			return fmt.Sprintf("the source %s declares %s (line %d), which the copy does not; %s", label, n, src.decls[n].line, fixEqual)
		}
	}
	for _, n := range cp.order {
		if why := compareDecl(cp.decls[n], src.decls[n], label); why != "" {
			return why
		}
	}
	return ""
}

// compareDecl names the first token pair where a copied declaration differs
// from its source, or returns "" when they are equal.
func compareDecl(cd, sd *decl, label string) string {
	return compareToks(cd.name, cd.toks, sd.toks, label)
}

func compareToks(name string, ct, st []tok, label string) string {
	for i := range max(len(ct), len(st)) {
		if i < len(ct) && i < len(st) && ct[i].text == st[i].text {
			continue
		}
		return fmt.Sprintf("%s differs from the source %s: copy %s vs source %s; %s", name, label, tokAt(name, ct, i), tokAt(name, st, i), fixEqual)
	}
	return ""
}

func tokAt(name string, toks []tok, i int) string {
	if i >= len(toks) {
		return fmt.Sprintf("line %d end of %s", toks[len(toks)-1].line, name)
	}
	t := toks[i]
	return "line " + strconv.Itoa(t.line) + " " + strconv.Quote(t.text)
}

// compareConsts compares the top-level constants a ruled copy keeps with
// their namesakes; a copy keeping none compares nothing and is refused. A Go
// blank spec is skipped: it holds the place of a deleted iota constant, and
// the iota token of each kept constant already pins those places.
func compareConsts(cp, src *unit, label string) string {
	kept := 0
	for _, n := range cp.order {
		cd := cp.decls[n]
		if !cd.isCons || cd.blank {
			continue
		}
		sd, ok := src.decls[n]
		if !ok || !sd.isCons {
			return fmt.Sprintf("the copy adds the constant %s (line %d), which the source %s does not declare as a constant; a ruled copy keeps only its source's constants, so delete it", n, cd.line, label)
		}
		if why := compareToks(n, cd.constToks(), sd.constToks(), label); why != "" {
			return why
		}
		kept++
	}
	if kept == 0 {
		return fmt.Sprintf("the copy keeps none of the constants of the source %s, so consts compares nothing; drop consts to compare the file whole, or drop the copy", label)
	}
	return ""
}
