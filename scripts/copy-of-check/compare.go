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
	if cd == nil {
		return fmt.Sprintf("the copy declares no %s, which the source %s does; %s", sd.name, label, fixEqual)
	}
	for i := range max(len(cd.toks), len(sd.toks)) {
		if i < len(cd.toks) && i < len(sd.toks) && cd.toks[i].text == sd.toks[i].text {
			continue
		}
		return fmt.Sprintf("%s differs from the source %s: copy %s vs source %s; %s", cd.name, label, tokAt(cd, i), tokAt(sd, i), fixEqual)
	}
	return ""
}

func tokAt(d *decl, i int) string {
	if i >= len(d.toks) {
		return fmt.Sprintf("line %d end of %s", d.toks[len(d.toks)-1].line, d.name)
	}
	t := d.toks[i]
	return "line " + strconv.Itoa(t.line) + " " + strconv.Quote(t.text)
}
