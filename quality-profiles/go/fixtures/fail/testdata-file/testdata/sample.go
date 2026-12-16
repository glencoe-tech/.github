// Package sample is test data.
package sample

import "os"

// Clean removes a stale file.
func Clean() {
	os.Remove("stale.txt")
}
