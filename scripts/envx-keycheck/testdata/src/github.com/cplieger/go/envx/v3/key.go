package envx

type Key struct{ name string }

type keyName string

func K(name keyName) Key { return Key{name: string(name)} }

func KeyOf(prefix keyName, name string) (Key, error) { return Key{name: string(prefix) + name}, nil }

// K is a method of the same name: only the package-level K is the key maker.
func (k Key) K() Key { return k }

func inPackage(s string) Key {
	_ = K("IN_PACKAGE")
	_, _ = KeyOf(keyName("P_"), s)
	_ = Key{}.K()
	return K(keyName(s)) // want `envx.K must be called directly, with a constant first argument`
}
