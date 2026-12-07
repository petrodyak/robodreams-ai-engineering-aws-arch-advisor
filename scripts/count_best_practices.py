"""Count the best-practice ids that the corpus names: the number behind "the documents name N
best practices" of the README and `REPORT-Course-Project.md`.

    uv run python scripts/count_best_practices.py   # writes evals/corpus/best_practices.json

A best-practice id is a Well-Architected id such as `REL09-BP01` or `GENSEC03-BP01`: two to eight
capital letters, two digits, `-BP`, two digits. The ids are read from the text of every chunk of
`data/rag/chunks.jsonl` (the HW 2 index), so an id the framework and a lens both name counts once.
Free and deterministic: no model, no network.
"""

import json
import re
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CHUNKS = ROOT / "data" / "rag" / "chunks.jsonl"
OUT = (
    ROOT / "evals" / "corpus" / "best_practices.json"
)  # not under data/rag/: that path starts the paid evals.yml
BEST_PRACTICE = re.compile(r"(?<![A-Z0-9])[A-Z]{2,8}\d{2}-BP\d{2}(?!\d)")


def count(lines: list[str]) -> dict:
    docs_of: dict[str, set[str]] = defaultdict(set)
    chunks = 0
    for line in lines:
        if not line.strip():
            continue
        chunk = json.loads(line)
        chunks += 1
        for found in BEST_PRACTICE.findall(chunk["text"]):
            docs_of[found].add(chunk["doc_id"])
    per_doc: dict[str, int] = defaultdict(int)
    for docs in docs_of.values():
        for doc in docs:
            per_doc[doc] += 1
    return {
        "pattern": BEST_PRACTICE.pattern,
        "chunks": chunks,
        "documents": len({d for docs in docs_of.values() for d in docs}),
        "distinct_ids": len(docs_of),
        "ids_per_document": dict(sorted(per_doc.items(), key=lambda kv: -kv[1])),
        "ids": sorted(docs_of),
    }


def main() -> None:
    result = count(CHUNKS.read_text(encoding="utf-8").splitlines())
    OUT.write_text(json.dumps(result, indent=1) + "\n", encoding="utf-8")
    print(
        f"{result['distinct_ids']} distinct best-practice ids in {result['documents']}"
        f" documents ({result['chunks']} chunks) → {OUT.relative_to(ROOT)}"
    )


if __name__ == "__main__":
    main()
