// Package main fetches a page.
package main

import (
	"fmt"
	"net/http"
	"os"
)

func main() {
	response, err := http.Get("https://example.test/")
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
	defer func() { _ = response.Body.Close() }()
	fmt.Println(response.Status)
}
