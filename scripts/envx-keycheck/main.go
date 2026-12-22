// Command envx-keycheck is a go vet tool (go vet -vettool) that reports every
// use of K or KeyOf from github.com/cplieger/go/envx, at any major version,
// other than a direct call with a constant first argument. That is the check
// envx.Key's documentation asks of a consumer's Go gate: with it, every Key
// names a code constant.
package main

import (
	"go/ast"
	"go/types"
	"regexp"

	"golang.org/x/tools/go/analysis"
	"golang.org/x/tools/go/analysis/unitchecker"
	"golang.org/x/tools/go/ast/inspector"
)

var envxPath = regexp.MustCompile(`^github\.com/cplieger/go/envx(/v[1-9]\d*)?$`)

var analyzer = &analysis.Analyzer{
	Name: "envxkey",
	Doc:  "report envx.K and envx.KeyOf used other than as a direct call with a constant first argument",
	Run:  run,
}

func main() { unitchecker.Main(analyzer) }

func run(pass *analysis.Pass) (any, error) {
	inspector.New(pass.Files).WithStack([]ast.Node{(*ast.Ident)(nil)}, func(n ast.Node, push bool, stack []ast.Node) bool {
		id, ok := n.(*ast.Ident)
		if ok && push && isKeyFunc(pass.TypesInfo.Uses[id]) && !constantCall(pass.TypesInfo, stack) {
			pass.Reportf(id.Pos(), "envx.%s must be called directly, with a constant first argument", id.Name)
		}
		return true
	})
	return nil, nil
}

// isKeyFunc reports whether obj is the package-level function K or KeyOf of
// an envx package.
func isKeyFunc(obj types.Object) bool {
	fn, ok := obj.(*types.Func)
	if !ok || fn.Pkg() == nil || fn.Name() != "K" && fn.Name() != "KeyOf" {
		return false
	}
	return fn.Pkg().Scope().Lookup(fn.Name()) == fn && envxPath.MatchString(fn.Pkg().Path())
}

// constantCall reports whether the identifier on top of stack, with its
// package qualifier and any parentheses around them, is the function of a
// call whose first argument is a constant.
func constantCall(info *types.Info, stack []ast.Node) bool {
	i := len(stack) - 1
	fun := stack[i]
	if sel, ok := stack[i-1].(*ast.SelectorExpr); ok && sel.Sel == fun {
		i, fun = i-1, sel
	}
	for {
		paren, ok := stack[i-1].(*ast.ParenExpr)
		if !ok {
			break
		}
		i, fun = i-1, paren
	}
	call, ok := stack[i-1].(*ast.CallExpr)
	return ok && call.Fun == fun && len(call.Args) > 0 && info.Types[call.Args[0]].Value != nil
}
