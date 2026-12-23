# Copyright 2026 Robert Patrick
# SPDX-License-Identifier: Apache-2.0

"""Command line for ``axlib collect``: save show commands from many devices.

Each device gets one text file, ``DIR/HOST.txt``, that ``axlib parse`` and
``axlib parse diff`` read with no extra options.  The credentials come from
axlib's credential lookup (``docs/CREDENTIALS.md``), never from an option or a
prompt.

One line per device goes to standard output as it finishes.  Problems and the
summary go to standard error.

Exit status: 0 every device was collected; 1 a device failed or rejected a
command, or the report could not be printed; 2 nothing was tried; 130
interrupted with Ctrl+C.

Dependencies:
    ``netmiko``: ``uv add 'axlib[collect]'``.

Example:
    ``axlib collect -p cisco_ios -o before -c "show cdp neighbors" sw1 sw2``
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import TextIO

from axlib.credentials.exceptions import CredentialError
from axlib.secrets import getkeys

from .errors import CollectError
from .runner import (
    DEFAULT_PORT,
    DEFAULT_TIMEOUT,
    DEFAULT_WORKERS,
    CollectReport,
    DeviceResult,
    Login,
    collect,
)

PROGRAM = "axlib collect"


def build_arg_parser() -> argparse.ArgumentParser:
    """Build the ``axlib collect`` argument parser.

    Args:
        None: Options are fixed by this module.

    Returns:
        argparse.ArgumentParser: The configured parser.

    Raises:
        None: Parser construction performs no I/O.
    """
    parser = argparse.ArgumentParser(
        prog=PROGRAM,
        description=(
            "Log in to devices over SSH, run show commands, and write one text "
            "file per device for axlib parse."
        ),
        epilog=(
            "Exit status: 0 every device collected, 1 a device failed or "
            "rejected a command, 2 nothing was tried, 130 interrupted. "
            "See docs/COLLECT.md."
        ),
    )
    parser.add_argument(
        "hosts",
        nargs="*",
        metavar="HOST",
        help="Device name or address.",
    )
    parser.add_argument(
        "--hosts",
        dest="hosts_file",
        metavar="FILE",
        help="Read more devices from FILE, one per line; '-' reads standard "
        "input. Blank lines and lines that start with # are ignored.",
    )
    parser.add_argument(
        "-c",
        "--command",
        dest="commands",
        action="append",
        default=[],
        metavar="COMMAND",
        help="Show command to run on every device. Repeatable.",
    )
    parser.add_argument(
        "--commands",
        dest="commands_file",
        metavar="FILE",
        help="Read more commands from FILE, one per line, like --hosts.",
    )
    parser.add_argument(
        "-p",
        "--platform",
        metavar="PLATFORM",
        help="The devices' platform as netmiko and ntc-templates name it, such "
        "as cisco_ios, cisco_xr, cisco_nxos, arista_eos, or juniper_junos "
        "(default: the one axlib parse uses).",
    )
    parser.add_argument(
        "-o",
        "--output",
        required=True,
        metavar="DIR",
        help="Directory for the HOST.txt files, created when missing. Nothing "
        "is tried when one of the files exists.",
    )
    parser.add_argument(
        "--service",
        metavar="NAME",
        help="Credential record to use (default: $USER, then the shared service).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_PORT,
        metavar="N",
        help=f"SSH port (default: {DEFAULT_PORT}).",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=DEFAULT_WORKERS,
        metavar="N",
        help=f"Devices to work on at the same time (default: {DEFAULT_WORKERS}).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT,
        metavar="SECONDS",
        help=f"Longest wait for one command's output (default: {DEFAULT_TIMEOUT:g}).",
    )
    parser.add_argument(
        "--accept-new-host-keys",
        action="store_true",
        help="Accept the host key of a device that is not in ~/.ssh/known_hosts, "
        "for this run. A key that changed is still refused.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print a JSON report instead of a line per device.",
    )
    return parser


def _read_list(source: str | None) -> list[str]:
    """Read devices or commands from a file, one per line.

    Args:
        source (str | None): File name, ``-`` for standard input, or ``None``.

    Returns:
        list[str]: The lines, without blank lines and ``#`` comments.

    Raises:
        CollectError: If the file cannot be read as UTF-8 text.
    """
    if source is None:
        return []
    try:
        if source == "-":
            text = sys.stdin.read()
        else:
            text = Path(source).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise CollectError(f"cannot read {source}: {exc}") from exc
    lines = (line.strip() for line in text.splitlines())
    return [line for line in lines if line and not line.startswith("#")]


def _count(number: int, noun: str) -> str:
    """Write a number with its noun.

    Args:
        number (int): How many.
        noun (str): The noun, singular.

    Returns:
        str: Text such as ``1 device`` or ``3 devices``.

    Raises:
        None: Only string formatting is performed.
    """
    return f"{number} {noun}{'s' * (number != 1)}"


def _summary(report: CollectReport) -> str:
    """Describe a whole collection on one line.

    Args:
        report (CollectReport): The report.

    Returns:
        str: Text such as ``3 devices: 2 collected, 1 failed``.

    Raises:
        None: Only stored results are counted.
    """
    states = [result.status for result in report.results]
    rejected = sum(len(result.rejected) for result in report.results)
    parts = [
        f"{states.count('collected')} collected",
        f"{states.count('failed')} failed",
    ]
    if "not-tried" in states:
        parts.append(f"{states.count('not-tried')} not tried")
    if rejected:
        parts.append(f"{_count(rejected, 'command')} rejected")
    return f"{_count(len(states), 'device')}: {', '.join(parts)}"


def _print(text: str, stream: TextIO) -> bool:
    """Print a line, and go on when that is not possible.

    The files matter more than the lines about them, so a closed pipe
    (``axlib collect ... | head -1``) or a full disk does not end the run.

    Args:
        text (str): The text.
        stream (TextIO): Standard output or standard error.

    Returns:
        bool: ``True`` when the text was written.

    Raises:
        None: A failed write is the return value.
    """
    try:
        print(text, file=stream, flush=True)
    except OSError:
        # Python would try the unwritten text again when it exits, and complain.
        # Give it the null device instead, as Python's own documentation does.
        os.dup2(os.open(os.devnull, os.O_WRONLY), stream.fileno())
        return False
    return True


def main(argv: Sequence[str] | None = None) -> int:
    """Run ``axlib collect``.

    Args:
        argv (Sequence[str] | None): Arguments excluding the program name.

    Returns:
        int: 0 every device collected, 1 a device failed or rejected a
            command, or the report could not be printed, 2 nothing was tried,
            130 interrupted.

    Raises:
        None: Expected errors are printed and turned into the exit status.
    """
    args = build_arg_parser().parse_args(argv)
    # Python prints log messages that no one handles, and paramiko logs a
    # traceback for a device that hangs up.  The report says it in one line.
    for name in ("netmiko", "paramiko"):
        logging.getLogger(name).setLevel(logging.CRITICAL + 1)

    printed = True

    def show(result: DeviceResult) -> None:
        """Print one device's result as soon as it is known.

        Args:
            result (DeviceResult): The device's result.

        Returns:
            None: Files go to standard output, problems to standard error.

        Raises:
            None: A line that cannot be printed does not end the run.
        """
        nonlocal printed
        if result.path and not args.json:
            count = _count(len(commands), "command")
            printed &= _print(f"{result.host}: {count} -> {result.path}", sys.stdout)
        for command in result.rejected:
            _print(f"{result.host}: rejected: {command}", sys.stderr)
        if result.error:
            _print(f"{result.host}: {result.error}", sys.stderr)

    try:
        hosts = args.hosts + _read_list(args.hosts_file)
        commands = args.commands + _read_list(args.commands_file)
        report = collect(
            hosts,
            commands,
            platform=args.platform,
            output_dir=args.output,
            login=Login(*getkeys(args.service)),
            port=args.port,
            workers=args.workers,
            timeout=args.timeout,
            accept_new_host_keys=args.accept_new_host_keys,
            on_result=show,
        )
    except KeyboardInterrupt:
        # Python waits for the logins that are being ended.  A second Ctrl+C
        # then stops the process at once, without a traceback.
        signal.signal(signal.SIGINT, signal.SIG_DFL)
        print(
            f"{PROGRAM}: interrupted; the files written are complete", file=sys.stderr
        )
        return 130
    except (CollectError, CredentialError) as exc:
        print(f"{PROGRAM}: {exc}", file=sys.stderr)
        return 2

    if args.json:
        printed = _print(json.dumps(report.to_dict(), indent=2), sys.stdout)
    _print(_summary(report), sys.stderr)
    return 0 if report.ok and printed else 1


if __name__ == "__main__":
    raise SystemExit(main())
