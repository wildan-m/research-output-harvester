"""Serves the corpus's repository and Crossref REST stand-ins over HTTP on 127.0.0.1.

    uv run python scripts/serve_local_sources.py corpus

Routes: /release-1/oai and /release-2/oai (OAI-PMH), /crossref/works/{doi} (Crossref REST).
"""

from __future__ import annotations

import argparse
from pathlib import Path

from roh.standins import local_server


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("folder", type=Path, help="corpus folder written by make_corpus.py")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    server = local_server(args.folder.resolve(), args.port)
    print(f"serving on http://127.0.0.1:{args.port} (Ctrl-C stops)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
