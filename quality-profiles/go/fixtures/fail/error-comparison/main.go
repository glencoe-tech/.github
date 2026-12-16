// Package main checks whether a file exists.
package main

import (
	"fmt"
	"os"
)

func main() {
	_, err := os.Stat("missing.txt")
	if err == os.ErrNotExist {
		fmt.Println("missing")
	}
}
