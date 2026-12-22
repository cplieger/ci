package a_test

import (
	"testing"

	envx "github.com/cplieger/go/envx/v3"
)

func TestExternal(t *testing.T) {
	_, _ = envx.KeyOf("P_", t.Name())
	h := envx.KeyOf // want `envx.KeyOf must be called`
	_ = h
}
