// re2_check — каждое выражение geosite должно приниматься regexp.Compile: Xray собирает
// правила им же и с негодным выражением не загрузит базу. Гейт (gate.py) проверяет это
// приближённо, на Python.
//
//	python tools/regexps.py geosite.dat | go run tools/re2_check.go
package main

import (
	"bufio"
	"encoding/json"
	"fmt"
	"os"
	"regexp"
)

func main() {
	total, bad := 0, 0
	in := bufio.NewScanner(os.Stdin)
	in.Buffer(make([]byte, 1<<20), 1<<20)
	for in.Scan() {
		var e struct{ Category, Pattern string }
		if err := json.Unmarshal(in.Bytes(), &e); err != nil {
			fmt.Fprintln(os.Stderr, "строка не разобрана:", err)
			os.Exit(1)
		}
		total++
		if _, err := regexp.Compile(e.Pattern); err != nil {
			bad++
			fmt.Printf("::error::%s: %q — %v\n", e.Category, e.Pattern, err)
		}
	}
	if err := in.Err(); err != nil || total == 0 {
		fmt.Fprintln(os.Stderr, "выражений не прочитано:", err)
		os.Exit(1)
	}
	fmt.Printf("выражений %d, негодных %d\n", total, bad)
	if bad > 0 {
		os.Exit(1)
	}
}
