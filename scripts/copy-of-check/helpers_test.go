package main

import (
	"os"
	"os/exec"
	"strings"
	"testing"
)

var testConfig = config{typescript: os.Getenv("COPY_OF_TYPESCRIPT")}

// prerequisite skips a test whose tool is missing, or fails it under
// COPY_OF_REQUIRE=1, where ci's own job must run every test.
func prerequisite(t *testing.T, missing bool, why string) {
	t.Helper()
	switch {
	case !missing:
	case os.Getenv("COPY_OF_REQUIRE") == "1":
		t.Fatalf("COPY_OF_REQUIRE=1 and %s", why)
	default:
		t.Skip(why)
	}
}

func needNode(t *testing.T) {
	t.Helper()
	_, err := exec.LookPath("node")
	prerequisite(t, err != nil, "node is not installed")
}

func needTS(t *testing.T) {
	t.Helper()
	needNode(t)
	prerequisite(t, testConfig.typescript == "", "set COPY_OF_TYPESCRIPT to the @typescript/typescript6 package dir")
}

// tick writes a TypeScript fixture held in a Go raw string, where ´ stands
// for the backtick a raw string cannot hold.
func tick(s string) string { return strings.ReplaceAll(s, "´", "`") }
