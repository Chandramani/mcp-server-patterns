"""Print word, line and character counts for a file in the workspace, as JSON."""
import collections
import json
import os
import re
import sys

if len(sys.argv) != 2:
    sys.exit("usage: count.py <file name>")
path = os.path.join(os.environ["WORKSPACE_DIR"], os.path.basename(sys.argv[1]))
with open(path, encoding="utf-8", errors="replace") as handle:
    text = handle.read()
words = re.findall(r"[A-Za-z']+", text.lower())
print(json.dumps({"file": os.path.basename(path), "characters": len(text), "lines": len(text.splitlines()),
                  "words": len(words), "top_words": collections.Counter(words).most_common(5)}))
