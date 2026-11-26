"""``python -m architectos`` / the ``architectos`` console script.

Dispatches to the desktop launcher, the MCP memory server, or the hook
installer so a pip-installed package and a frozen binary share one argv shape:

    architectos                  # start the local app
    architectos hook install --client all
    architectos mcp              # MCP stdio server
    architectos capture-reprocess [--apply]
"""

from __future__ import annotations

import argparse
import json
import sys


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    command = args[0] if args else "serve"
    rest = args[1:] if args else []
    if command in {"serve", "run"}:
        from .launcher import main as launcher_main

        return launcher_main(rest)
    if command == "hook":
        from .agent_hooks import main as hook_main

        return hook_main(rest)
    if command in {"vector-runtime", "sqlite-vec"}:
        from .vec_runtime import cli_vector_runtime

        return cli_vector_runtime(rest)
    if command == "mcp":
        from .mcp_server import main as mcp_main

        return mcp_main(rest)
    if command == "capture-reprocess":
        return _capture_reprocess(rest)
    if command in {"-h", "--help", "help"}:
        sys.stdout.write(
            "Usage: architectos [serve|hook|mcp|vector-runtime|capture-reprocess] ...\n"
            "  serve           Start the local desktop server (default).\n"
            "  hook            Install, uninstall, doctor, or capture agent hooks.\n"
            "  mcp             Run the MCP memory server on stdio.\n"
            "  vector-runtime  Probe sqlite-vec (optional fast memory search).\n"
            "  capture-reprocess  Decide the capture atoms an earlier review mode queued by the auto rules\n"
            "                  (a dry run that prints the plan; --apply writes after a backup).\n"
        )
        return 0
    # Bare launcher flags (`--port 8766`) still start the app.
    from .launcher import main as launcher_main

    return launcher_main(args)


def _capture_reprocess(argv: list[str]) -> int:
    """Print the result of ``reprocess_capture_queue`` as JSON; exit 1 when it was refused or stopped midway."""
    from .paths import resolve_project_root
    from .service import ArchitectOSService

    parser = argparse.ArgumentParser(
        prog="architectos capture-reprocess",
        description="Decide the open capture atoms by the auto capture rules (memory_capture.mode must be auto).",
    )
    parser.add_argument("--apply", action="store_true", help="write the decisions (default: a dry run that prints the plan)")
    args = parser.parse_args(argv)
    result = ArchitectOSService(resolve_project_root()).reprocess_capture_queue(dry_run=not args.apply)
    sys.stdout.write(json.dumps(result, indent=2, sort_keys=True) + "\n")
    return 1 if result["status"] in {"mode_not_auto", "busy", "stopped"} else 0


if __name__ == "__main__":
    raise SystemExit(main())
