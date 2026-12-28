"""Command line entry point: `momentum`."""

from __future__ import annotations

import argparse
import math
import sys
from collections.abc import Sequence

from momentum import __version__
from momentum.db.startup import StartupError
from momentum.doctor import run_doctor

_STUBS = {
    "init": "create config and data directories",
    "setup-voice": "download and verify the speech-to-text model",
}


def _seconds(text: str) -> float:
    value = float(text)
    if not (math.isfinite(value) and value >= 0):
        raise argparse.ArgumentTypeError("must be 0 or more seconds")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="momentum", description="Momentum: a local-first assistant.")
    parser.add_argument("--version", action="version", version=f"momentum {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")
    doctor = sub.add_parser("doctor", help="check the environment and optionally probe the LLM endpoint")
    doctor.add_argument("--llm", action="store_true", help="probe the LLM endpoint (a handful of tiny requests)")
    doctor.add_argument("--base-url", default=None, help="endpoint to probe (default: LLM_BASE_URL)")
    doctor.add_argument("--gap", type=_seconds, default=1.0, help="seconds between probe requests (default: 1)")
    sub.add_parser("daemon", help="run the reminder daemon (`momentum daemon --help` for its options)")
    notify = sub.add_parser("notify", help="install, remove or check the reminder service (systemd user unit)")
    notify.add_argument("notify_args", nargs=argparse.REMAINDER)
    serve = sub.add_parser("serve", help="start the local web UI (127.0.0.1 only)")
    serve.add_argument("--port", type=int, default=8765, help="port to listen on (default: 8765)")
    transcribe = sub.add_parser("transcribe", help="turn a short audio file into text here (nothing is saved)")
    transcribe.add_argument("file", help="audio file (wav, webm, ogg or mp4; at most 120 seconds and 5 MB)")
    for name, text in _STUBS.items():
        sub.add_parser(name, help=f"{text} (not implemented yet)")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    try:
        return _run(argv)
    except StartupError as exc:  # one line, no traceback: what is wrong and what to do
        print(f"momentum: {exc}", file=sys.stderr)
        return 1


def _run(argv: Sequence[str] | None) -> int:
    args_in = list(sys.argv[1:] if argv is None else argv)
    if args_in[:1] == ["daemon"]:  # its own options (--db, --capture ...) go to the daemon's parser unchanged
        from momentum.daemon.loop import main as daemon_main

        return daemon_main(args_in[1:])
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return 0
    if args.command == "doctor":
        return run_doctor(llm=args.llm, base_url=args.base_url, gap_s=args.gap)
    if args.command == "notify":
        from momentum.notify_cli import run as notify_run

        return notify_run(args.notify_args)
    if args.command == "serve":
        from momentum.web.server import serve as serve_web

        return serve_web(args.port)
    if args.command == "transcribe":
        from momentum.voice.cli import transcribe_file

        return transcribe_file(args.file)
    print(f"momentum {args.command}: not implemented yet", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
