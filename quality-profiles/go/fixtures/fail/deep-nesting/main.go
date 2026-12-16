// Package main classifies numbers.
package main

import (
	"fmt"
	"os"
)

func classify(a, b, c, d, e int) string {
	if a > 0 {
		if b > 0 {
			if c > 0 {
				if d > 0 {
					if e > 0 {
						return "all"
					} else if e < 0 {
						return "e"
					}
					for i := 0; i < e; i++ {
						if i%2 == 0 && i%3 == 0 || i%5 == 0 {
							return "loop"
						}
					}
				} else if d < 0 {
					return "d"
				}
			} else if c < 0 {
				return "c"
			}
		} else if b < 0 {
			return "b"
		}
	}
	return "none"
}

func main() {
	fmt.Println(classify(len(os.Args), 1, 1, 1, 1))
}
