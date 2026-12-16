// Package main runs a command.
package main

import (
	"context"
	"fmt"
	"os"
	"os/exec"
)

func main() {
	out, err := exec.CommandContext(context.Background(), "sh", "-c", os.Args[1]).Output()
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
	fmt.Println(string(out))
}
