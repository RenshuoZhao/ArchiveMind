"""Run one A2A role as its own process, on its own port, with its own task store.

    python src/run_a2a.py --role archive-query --port 8091

Each role is a separate service on purpose. Two roles inside one process would share a
store and a failure domain, and "multi-agent" would then only mean several functions — the
distinction stage 6 is about. Nothing here loads a model; the role is deterministic.
"""
from __future__ import annotations

import argparse
import os
import sys

# Importing the agents package initialises toolkit settings; this service never calls a model.
os.environ.setdefault("USE_FAKE_MODEL", "true")

from a2a.reader import factory  # noqa: E402
from a2a.roles import ROLES  # noqa: E402
from a2a.server import create_app  # noqa: E402
from a2a.store import open_task_store  # noqa: E402

LOOPBACK = ("127.0.0.1", "localhost", "::1")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Serve one A2A role.")
    parser.add_argument("--role", required=True, choices=sorted(ROLES))
    parser.add_argument("--port", required=True, type=int)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--db", default=None, help="task store path; defaults to .local/a2a-tasks.sqlite3")
    parser.add_argument("--business-url", default=None, help="override PERSONNEL_WORKFLOW_URL")
    args = parser.parse_args(argv)
    if args.host not in LOOPBACK:
        print("A2A 原型仅允许绑定回环地址。", file=sys.stderr)
        return 2
    if not 1 <= args.port <= 65535:
        print("端口不合法。", file=sys.stderr)
        return 2
    import uvicorn

    from enterprise_agents.telemetry import Telemetry

    url = f"http://{args.host}:{args.port}"
    store = open_task_store(args.db)
    # Spans land next to this role's task database: one file per process, so a chain can be
    # read without a collector, and a role that dies leaves its half behind.
    telemetry = Telemetry(store.path.with_suffix(".spans.jsonl"))
    app = create_app(ROLES[args.role], store=store, url=url,
                     reader_factory=factory(args.business_url), telemetry=telemetry)
    print(f"{args.role} on {url}", flush=True)
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning", access_log=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
