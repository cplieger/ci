package main

import (
	"testing"

	"golang.org/x/tools/go/analysis/analysistest"
)

func TestAnalyzer(t *testing.T) {
	analysistest.Run(t, analysistest.TestData(), analyzer,
		"a", "b", "github.com/cplieger/go/envx", "github.com/cplieger/go/envx/v3")
}
