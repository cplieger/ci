package envx

type Key struct{ name string }

type keyName string

func K(name keyName) Key { return Key{name: string(name)} }

func KeyOf(prefix keyName, name string) (Key, error) { return Key{name: string(prefix) + name}, nil }
