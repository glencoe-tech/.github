// Package main silences linters with their own directives instead of nolint.
package main

import (
	"context"
	"fmt"
	"net/http"
	"os"
	"os/exec"
)

// Colour is a colour.
type Colour int

// The colours.
const (
	Red Colour = iota
	Green
)

// bodyclose:handled
func fetch(ctx context.Context) (*http.Response, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, "https://example.invalid", nil)
	if err != nil {
		return nil, err
	}
	return http.DefaultClient.Do(req)
}

func name(c Colour) string {
	//exhaustive:ignore
	switch c {
	case Red:
		return "red"
	}
	return "other"
}

//revive:disable:exported

// Exported has a doc comment.
func Exported() {}

//revive:enable:exported

func main() {
	ctx := context.Background()
	first := exec.CommandContext(ctx, os.Args[1])  // #nosec G204 G702 -- the fixture's point
	second := exec.CommandContext(ctx, os.Args[1]) //gosec:disable G204 G702 -- the fixture's point
	if resp, err := fetch(ctx); err == nil {
		fmt.Println(resp.StatusCode, name(Green), first.Run(), second.Run())
	}
	Exported()
	glued(ctx)
}
