"""Runs both corpus releases through the command line against a private PostgreSQL.

    uv run python scripts/local_run.py --reports docs/reports

Everything happens in a temporary folder: the corpus is written, the OAI-PMH and Crossref
stand-ins are served on a free local port, PostgreSQL is started from the ``pgserver``
package (dev group), and ``roh run`` is called once per release. The quality reports are
copied to ``--reports``; everything else is removed at the end.
"""

from __future__ import annotations

import argparse
import shutil
import socket
import tempfile
import threading
from pathlib import Path

import pgserver

from roh.cli import main as roh
from roh.corpus import build_corpus, write_corpus
from roh.standins import local_server

ROOT = Path(__file__).resolve().parent.parent


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--reports", type=Path, default=ROOT / "docs" / "reports")
    args = parser.parse_args()

    work = Path(tempfile.mkdtemp(prefix="roh-local-"))
    port = _free_port()
    paths = write_corpus(
        build_corpus(), work / "corpus", ROOT / "config" / "harrowfield.yaml", port
    )
    server = local_server(work / "corpus", port)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    database = pgserver.get_server(work / "pg", cleanup_mode="stop")
    try:
        url = database.get_uri()
        for number in (1, 2):
            config = str(paths[f"config_{number}"])
            if roh(["--config", config, "--database-url", url, "run"]) != 0:
                raise SystemExit(f"release {number} failed")
        args.reports.mkdir(parents=True, exist_ok=True)
        for report in sorted((work / "corpus" / "state" / "reports").iterdir()):
            shutil.copy(report, args.reports / report.name)
            print(f"wrote {args.reports / report.name}")
    finally:
        database.cleanup()
        server.shutdown()
        server.server_close()
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    main()
