---
name: word-count
description: Count the words, lines and characters in a text file, and list its most frequent words.
allowed-scripts: scripts/count.py
---

# Word count

Use this skill when someone asks how long a document is or which words it uses most.

1. Find the file with `list_files`.
2. Run `scripts/count.py` with the file name as its only argument, using `run_skill_script`.
3. Report the totals. Mention the top words only if they were asked for.

The script reads the file from the workspace and prints JSON. It changes nothing.
