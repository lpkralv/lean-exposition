# Repair false or unsupported claims

Read the numbered manuscript.md, the findings in claims.json and the staged evidence. Use no web. Correct the false or unsupported part of each item while preserving the argument and its connections. An empty replacement removes an item when the argument can spare it. Leave uncertain repairs for the gate.

Return a JSON object with an edits array. Each row gives id and replacement for the exact item text. Keep Markdown syntax and double each literal backslash in JSON strings. Make one edit per item.
