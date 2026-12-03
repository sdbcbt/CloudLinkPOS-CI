"""仅报告首个已知 unittest 失败名称在固定清单中的编号。"""
import hashlib
import re
import sys
from pathlib import Path

identifiers = Path(__file__).with_name("context-case-ids.txt").read_text().splitlines()
with open(sys.argv[1], "rb") as log:
    for line in log:
        match = re.match(rb"^(?:FAIL|ERROR): (test_[A-Za-z0-9_]+) \(", line)
        if match:
            digest = hashlib.sha256(match[1]).hexdigest()
            if digest in identifiers:
                print(identifiers.index(digest) + 1)
                break
    else:
        print("unknown")
