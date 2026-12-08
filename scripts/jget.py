#!/usr/bin/env python3
"""从 JSON 文件中按点路径取标量，供 reproduce.sh 使用（仅用标准库）。

用法: python3 scripts/jget.py response.json report.report_id
"""

from __future__ import annotations

import json
import sys


def main() -> int:
    if len(sys.argv) != 3:
        print("usage: jget.py <json-file> <dotted.path>", file=sys.stderr)
        return 2
    path, dotted = sys.argv[1], sys.argv[2]
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    cur = data
    for part in dotted.split("."):
        if isinstance(cur, list):
            cur = cur[int(part)]
        else:
            cur = cur[part]
    if cur is None:
        print("")
    elif isinstance(cur, (dict, list)):
        print(json.dumps(cur, ensure_ascii=False))
    else:
        print(cur)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
