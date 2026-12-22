package a

import (
	"testing"

	envx "github.com/cplieger/go/envx/v3"
)

func TestInternal(t *testing.T) {
	_ = envx.K("TEST")
	g := envx.K // want `envx.K must be called`
	_ = g
}
