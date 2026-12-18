package main

import (
	"context"
	"os"
	"os/exec"
)

//gocyclo:ignore
func cyclo() {}

//gocognit:ignore
func cognit() {}

//lint:ignore U1000 kept for later
func unusedHelper() {}

func glued(ctx context.Context) {
	cmd := exec.CommandContext(ctx, os.Args[1]) // #nosecG204 the tag glued to its rule
	_ = cmd.Run()
	os.Remove("stale.txt") // /nolint:errcheck // a stray slash
	cyclo()
	cognit()
	moved()
}

func moved() {
//line elsewhere.y:1
	os.Remove("moved.txt")
}
