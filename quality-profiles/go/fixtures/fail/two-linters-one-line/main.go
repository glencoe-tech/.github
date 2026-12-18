// Package main loosens a file's permissions on one line that two linters flag.
package main

import "os"

func main() {
	os.Chmod("shared.txt", 0o777)
}
