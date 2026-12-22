package a

import (
	"reflect"

	root "github.com/cplieger/go/envx"
	envx "github.com/cplieger/go/envx/v3"
)

const named = "NAMED"

func accepted(name string) {
	_ = envx.K("A")
	_ = (envx.K)("B")
	_ = (envx.K)("C")
	_ = envx.K(named)
	_ = envx.K("A_" + "B")
	_, _ = envx.KeyOf("P_", name)
	_ = root.K("ROOT")
	defer envx.K("DEFERRED")
}

func adapt[T ~string](f func(T) envx.Key, s string) envx.Key { return f(T(s)) }

func relay(string, any) {}

func values(s string) any {
	f := envx.K // want `envx.K must be called directly, with a constant first argument`
	_ = f
	_ = adapt(envx.K, s)            // want `envx.K must be called`
	_ = reflect.ValueOf(envx.KeyOf) // want `envx.KeyOf must be called`
	_ = []any{envx.K}               // want `envx.K must be called`
	relay("A", envx.K)              // want `envx.K must be called`
	defer relay("A", envx.KeyOf)    // want `envx.KeyOf must be called`
	go relay("A", envx.K)           // want `envx.K must be called`
	_ = root.KeyOf                  // want `envx.KeyOf must be called`
	return envx.K                   // want `envx.K must be called`
}
