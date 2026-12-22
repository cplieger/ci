package b

import . "github.com/cplieger/go/envx/v3"

func dot() any {
	_ = K("DOT")
	return KeyOf // want `envx.KeyOf must be called`
}
