// Package main removes a file.
package main

import "os"

func main() {
	os.Remove("stale.txt") //nolint:errcheck // not important
}
