"""Выражения regexp: из geosite.dat — по одному JSON на строку, для tools/re2_check.go.

    python tools/regexps.py geosite.dat | go run tools/re2_check.go
"""
import json
import sys

import gate

with open(sys.argv[1], "rb") as f:
    blob = f.read()
for name, (_, entries) in gate.parse_categories(blob, True).items():
    for typ, value in sorted(entries):
        if typ == gate.REGEX:
            print(json.dumps({"category": name, "pattern": value}))
