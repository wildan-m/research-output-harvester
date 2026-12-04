"""Writes the synthetic corpus: two OpenAlex snapshot releases, a Crossref data file,
repository records for the OAI-PMH stand-in, Crossref REST answers and one configuration
file per release.

    uv run python scripts/make_corpus.py corpus
"""

from __future__ import annotations

import argparse
from pathlib import Path

from roh.corpus import build_corpus, write_corpus

ROOT = Path(__file__).resolve().parent.parent


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("folder", type=Path, help="where to write the corpus")
    parser.add_argument("--port", type=int, default=8765, help="port of the local stand-ins")
    parser.add_argument(
        "--background", type=int, default=250, help="background works per OpenAlex partition"
    )
    args = parser.parse_args()
    corpus = build_corpus(background_per_partition=args.background)
    paths = write_corpus(corpus, args.folder, ROOT / "config" / "harrowfield.yaml", args.port)
    for name, path in paths.items():
        print(f"{name:14} {path}")


if __name__ == "__main__":
    main()
