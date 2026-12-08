// Package secret protects SendKeys at rest. On Windows it uses DPAPI (bound
// to the current user); elsewhere it uses AES-GCM with a key file readable
// only by the owner. Keys are never written to logs.
package secret

// Box encrypts and decrypts small secrets.
type Box interface {
	Seal(plain []byte) ([]byte, error)
	Open(sealed []byte) ([]byte, error)
	Kind() string
}
