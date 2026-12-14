// Package svc is a nested module.
package svc

import "os"

// Clean removes a stale file.
func Clean() {
	os.Remove("stale.txt")
}
