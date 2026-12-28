package c

import (
	"github.com/cplieger/go/core/envx"
	envx2 "github.com/cplieger/go/core/v2/envx"
)

func core(name string) []any {
	_ = envx.K("CORE")
	_, _ = envx2.KeyOf("P_", name)
	return []any{
		envx.K,      // want `envx.K must be called directly, with a constant first argument`
		envx2.KeyOf, // want `envx.KeyOf must be called`
	}
}
