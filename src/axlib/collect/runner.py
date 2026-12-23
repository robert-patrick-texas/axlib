# Copyright 2026 Robert Patrick
# SPDX-License-Identifier: Apache-2.0

"""Run a collection: check it, log in to the devices, write one file for each.

Four rules make a collection safe to run in a change window and safe to
compare afterwards:

* **Show commands only.**  Anything else is refused before the first login.
  This catches a slip, such as a pasted ``reload``.  It does not stop an
  operator who means harm: ``show running-config | redirect ...`` is a show
  command too.
* **A new collection never mixes with an old one.**  When any output file
  exists already, nothing is tried.
* **All or nothing for each device.**  A device that fails part way gets no
  file, so ``axlib parse diff`` shows the device as missing rather than half of
  its commands as gone.
* **One login at a time until one is accepted.**  A wrong password tried on
  many devices at once can lock the account on the AAA server, and so can a
  wrong enable secret.  When a device refuses the login before any device
  accepted it, the run stops.  So does a device that fails after it may have
  been given the password.

Dependencies:
    ``netmiko`` (``uv add 'axlib[collect]'``), imported when a collection
    starts.

Example::

    import axlib as ax
    from axlib.collect import Login, collect

    report = collect(
        ["sw1", "sw2"],
        ["show cdp neighbors", "show ip interface brief"],
        platform="cisco_ios",
        output_dir="before",
        login=Login(*ax.getkeys()),
    )
    print("complete" if report.ok else [r.host for r in report.failed])
"""

from __future__ import annotations

import contextlib
import errno
import os
import re
import socket
import threading
from collections import deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from axlib.parse.capture import BARE_COMMAND
from axlib.parse.errors import ParseError
from axlib.parse.settings import load_parse_settings

from .errors import (
    INSTALL_HINT,
    CollectDependencyError,
    CollectError,
    DeviceError,
    LoginRejectedError,
)

if TYPE_CHECKING:
    from .device import DeviceSession

DEFAULT_PORT = 22
DEFAULT_WORKERS = 10
DEFAULT_TIMEOUT = 60.0


@dataclass(frozen=True, slots=True)
class Login:
    """Device credentials, in the order :func:`axlib.getkeys` returns them.

    Attributes:
        username: The network username.
        password: The login password.  It is left out of ``repr()``, so a log
            line or a traceback that shows the object does not show it.
        enable: The enable secret, or ``None``; left out of ``repr()`` too.
    """

    username: str | None
    password: str | None = field(repr=False)
    enable: str | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class DeviceResult:
    """What happened on one device.

    Attributes:
        host: The device's name or address, as given.
        status: ``collected``; ``failed``; or ``not-tried``, when the run
            stopped because another device did not accept the login.
        path: The file written, or ``None``.
        rejected: Commands the device refused.  The file holds its answers.
        error: Why there is no file, or ``None``.
    """

    host: str
    status: Literal["collected", "failed", "not-tried"]
    path: Path | None = None
    rejected: tuple[str, ...] = ()
    error: str | None = None

    def to_dict(self) -> dict[str, object]:
        """Return the result as a JSON-ready dictionary.

        Args:
            None: The result's own fields are used.

        Returns:
            dict[str, object]: ``host``, ``status``, ``file``, ``rejected``,
                and ``error``.

        Raises:
            None: Only field copying is performed.
        """
        return {
            "host": self.host,
            "status": self.status,
            "file": str(self.path) if self.path else None,
            "rejected": list(self.rejected),
            "error": self.error,
        }


@dataclass(frozen=True, slots=True)
class CollectReport:
    """The outcome of a collection.

    Attributes:
        commands: The commands, in the order they ran on every device.
        results: One result per device, in the order the devices were given.
    """

    commands: tuple[str, ...]
    results: tuple[DeviceResult, ...]

    @property
    def failed(self) -> tuple[DeviceResult, ...]:
        """List the devices that have no file.

        Args:
            None: The report's own results are read.

        Returns:
            tuple[DeviceResult, ...]: Devices that failed or were not tried.

        Raises:
            None: Only stored results are inspected.
        """
        return tuple(item for item in self.results if item.status != "collected")

    @property
    def ok(self) -> bool:
        """Report whether the collection is complete.

        Args:
            None: The report's own results are read.

        Returns:
            bool: ``True`` when every device has a file and refused no command.

        Raises:
            None: Only stored results are inspected.
        """
        return not self.failed and not any(item.rejected for item in self.results)

    def to_dict(self) -> dict[str, object]:
        """Return the report as a JSON-ready dictionary.

        Args:
            None: The report's own fields are used.

        Returns:
            dict[str, object]: ``commands``, and ``devices`` with one
                dictionary per device.

        Raises:
            None: Only field copying is performed.
        """
        return {
            "commands": list(self.commands),
            "devices": [item.to_dict() for item in self.results],
        }


@dataclass
class _Run:
    """The logins and files of one collection while it runs.

    Attributes:
        open_session: Logs in to the device it is given.
        commands: The commands to run on every device.
        targets: The file to write for each device.
        connections: Every connection made, so Ctrl+C can end them, also in
            the middle of a login.
        stopped: Set when the run is being abandoned.
    """

    open_session: Callable[..., DeviceSession]
    commands: Sequence[str]
    targets: Mapping[str, Path]
    connections: list[socket.socket] = field(default_factory=list)
    stopped: threading.Event = field(default_factory=threading.Event)

    def watch(self, connection: socket.socket) -> None:
        """Remember a connection, so :meth:`stop` can end it.

        Args:
            connection (socket.socket): A connection to a device.

        Returns:
            None: The connection is remembered.

        Raises:
            None: Ending a connection does not raise.
        """
        self.connections.append(connection)
        # stop() may have gone through the list just before this one was added,
        # so whichever of the two comes second ends it.
        if self.stopped.is_set():
            _hang_up(connection)

    def save(self, host: str, session: DeviceSession) -> DeviceResult:
        """Run the commands on a logged-in device and write its file.

        Args:
            host (str): The device.
            session (DeviceSession): Its session, closed when this returns.

        Returns:
            DeviceResult: The file written, or why there is none.

        Raises:
            None: A failure is the device's result.
        """
        path = self.targets[host]
        try:
            text, rejected = session.run(self.commands)
            _write_new(path, text)
        except DeviceError as exc:
            return DeviceResult(host, "failed", error=str(exc))
        except OSError as exc:
            message = f"cannot write {path}: {exc.strerror}"
            return DeviceResult(host, "failed", error=message)
        finally:
            session.close()
        return DeviceResult(host, "collected", path, rejected)

    def log_in_and_save(self, host: str) -> DeviceResult:
        """Collect one device from login to file.

        Args:
            host (str): The device.

        Returns:
            DeviceResult: The file written, or why there is none.

        Raises:
            None: A failure is the device's result.
        """
        try:
            session = self.open_session(host, on_connect=self.watch)
        except DeviceError as exc:
            return DeviceResult(host, "failed", error=str(exc))
        return self.save(host, session)

    def stop(self) -> None:
        """Abandon the run: end every login and session.

        Args:
            None: The run's own connections are ended.

        Returns:
            None: Threads that wait for a device fail within moments.

        Raises:
            None: Ending a connection does not raise.
        """
        self.stopped.set()
        for connection in list(self.connections):
            _hang_up(connection)

    def collect_all(self, workers: int, record: Callable[[DeviceResult], None]) -> None:
        """Collect every device, in parallel once a login was accepted.

        Args:
            workers (int): Devices to work on at the same time.
            record (Callable[[DeviceResult], None]): Receives each result as
                it is known, in the calling thread.

        Returns:
            None: Results go to ``record``.

        Raises:
            KeyboardInterrupt: If the operator pressed Ctrl+C; devices not
                started are cancelled and open sessions closed.
        """
        waiting = deque(self.targets)
        futures: list[Future[DeviceResult]] = []
        pool = ThreadPoolExecutor(max_workers=workers)
        try:
            while waiting and not futures:
                host = waiting.popleft()
                try:
                    session = self.open_session(host, on_connect=self.watch)
                except LoginRejectedError as exc:
                    record(DeviceResult(host, "failed", error=str(exc)))
                    reason = f"not tried: {host} did not accept the login"
                    while waiting:
                        other = waiting.popleft()
                        record(DeviceResult(other, "not-tried", error=reason))
                except DeviceError as exc:
                    record(DeviceResult(host, "failed", error=str(exc)))
                else:
                    futures.append(pool.submit(self.save, host, session))
            futures += [pool.submit(self.log_in_and_save, host) for host in waiting]
            for future in as_completed(futures):
                record(future.result())
        except BaseException:
            pool.shutdown(wait=False, cancel_futures=True)
            self.stop()
            raise
        pool.shutdown()


def _hang_up(connection: socket.socket) -> None:
    """End a connection that another thread may be waiting on.

    Args:
        connection (socket.socket): The connection, open or closed.

    Returns:
        None: The waiting thread sees the end of the connection.

    Raises:
        None: The connection may be gone already, which is no error here.
    """
    # close() would leave the other thread waiting; shutdown() wakes it.
    with contextlib.suppress(OSError):
        connection.shutdown(socket.SHUT_RDWR)


def _write_new(path: Path, text: str) -> None:
    """Write a device's file, which must not exist yet.

    Args:
        path (pathlib.Path): The file.
        text (str): Its content.

    Returns:
        None: The file is written; the process umask sets its mode.

    Raises:
        OSError: If the file exists or cannot be written.  No partial file is
            left behind.
    """
    with path.open("x", encoding="utf-8") as handle:
        try:
            handle.write(text)
            handle.flush()
        except OSError:
            path.unlink()
            raise


def _checked_hosts(hosts: Iterable[str]) -> list[str]:
    """Drop repeated devices and refuse names that cannot name a file.

    Args:
        hosts (Iterable[str]): Device names or addresses.

    Returns:
        list[str]: The devices, in the order given.

    Raises:
        CollectError: If there are none, or a name is not usable.
    """
    names = list(dict.fromkeys(hosts))
    if not names:
        raise CollectError("no devices: name a HOST or use --hosts FILE")
    for name in names:
        if not name.isprintable() or not re.match(r"[^\s/.\-][^\s/]*\Z", name):
            raise CollectError(
                f"cannot use {name!r} as a device name: it names a file, so it "
                "must not hold '/' or a space, or start with '.' or '-'"
            )
    return names


def _checked_commands(commands: Iterable[str]) -> tuple[str, ...]:
    """Refuse everything but show commands.

    Args:
        commands (Iterable[str]): The commands to run.

    Returns:
        tuple[str, ...]: The commands, unchanged.

    Raises:
        CollectError: If there are none, or one is not a show command.
    """
    wanted = tuple(commands)
    if not wanted:
        raise CollectError("no commands: use -c COMMAND or --commands FILE")
    for command in wanted:
        # A device also acts on a carriage return, and on other control
        # characters, so more than the newline is refused.
        if not command.isprintable() or not BARE_COMMAND.match(command):
            raise CollectError(
                f"not a show command: {command!r}. axlib collect runs only show "
                "and display commands, one to a line"
            )
    return wanted


def _configured_platform() -> str:
    """Return the platform ``axlib parse`` would use.

    Args:
        None: The environment and ``axlib.toml`` are read.

    Returns:
        str: The platform name.

    Raises:
        CollectError: If none is configured, or a setting is invalid.
    """
    try:
        platform = load_parse_settings().platform
    except ParseError as exc:
        raise CollectError(str(exc)) from exc
    if platform is None:
        raise CollectError(
            "no platform given: use --platform (for example cisco_ios), "
            "AXLIB_TEXTFSM_PLATFORM, or platform in [textfsm] of axlib.toml"
        )
    return platform


def _prepare_targets(hosts: Sequence[str], directory: Path) -> dict[str, Path]:
    """Choose each device's file and create the directory.

    Args:
        hosts (Sequence[str]): The devices.
        directory (pathlib.Path): Where the files go.

    Returns:
        dict[str, pathlib.Path]: ``DIR/HOST.txt`` for each device, in order.

    Raises:
        CollectError: If a file exists, or the directory cannot be created or
            written to.
    """
    targets = {host: directory / f"{host}.txt" for host in hosts}
    try:
        for path in targets.values():
            # exists() follows a link, so a dangling one needs its own check.
            if path.exists() or path.is_symlink():
                raise CollectError(
                    f"{path} exists already: collect into a new directory. "
                    "No device was tried"
                )
        directory.mkdir(parents=True, exist_ok=True)
        if not os.access(directory, os.W_OK | os.X_OK):
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES))
    except OSError as exc:
        raise CollectError(f"cannot use {directory}: {exc.strerror}") from exc
    return targets


def collect(
    hosts: Iterable[str],
    commands: Iterable[str],
    *,
    output_dir: str | os.PathLike[str],
    login: Login,
    platform: str | None = None,
    port: int = DEFAULT_PORT,
    workers: int = DEFAULT_WORKERS,
    timeout: float = DEFAULT_TIMEOUT,
    accept_new_host_keys: bool = False,
    on_result: Callable[[DeviceResult], None] | None = None,
) -> CollectReport:
    """Run show commands on many devices and write one text file for each.

    Args:
        hosts (Iterable[str]): Device names or addresses; repeats are dropped.
        commands (Iterable[str]): Show commands to run on every device.
        output_dir (str | os.PathLike[str]): Directory for the ``HOST.txt``
            files, created when missing.
        login (Login): The credentials, such as ``Login(*ax.getkeys())``.
        platform (str | None): netmiko's platform name; ``None`` uses the one
            ``axlib parse`` uses.
        port (int): SSH port.
        workers (int): Devices to work on at the same time.
        timeout (float): Longest wait for one command's output, in seconds.
        accept_new_host_keys (bool): Accept the host key of a device that is
            not in ``~/.ssh/known_hosts``, for this run only.  A key that
            changed is refused either way.
        on_result (Callable[[DeviceResult], None] | None): Called with each
            device's result as it is known, in the calling thread.

    Returns:
        CollectReport: What happened on each device.  A device that fails is
            in the report; it does not raise.

    Raises:
        CollectDependencyError: If netmiko is not installed.
        CollectError: If the collection cannot start as asked; no device was
            tried.
        KeyboardInterrupt: If the operator pressed Ctrl+C.  Files already
            written are complete.
    """
    names = _checked_hosts(hosts)
    wanted = _checked_commands(commands)
    if not 1 <= port <= 65535:
        raise CollectError("the port must be 1 to 65535")
    if workers < 1:
        raise CollectError("the number of workers must be 1 or more")
    if timeout <= 0:
        raise CollectError("the timeout must be more than 0 seconds")
    try:
        from .device import check_known_hosts, check_platform, open_session
    except ImportError as exc:
        raise CollectDependencyError(
            f"netmiko is not installed: {INSTALL_HINT}"
        ) from exc
    platform = platform or _configured_platform()
    check_platform(platform, wanted)
    if not login.username or not login.password:
        raise CollectError(
            "no network username or password: store them or set NETUSER and "
            "NETPASS (docs/CREDENTIALS.md)"
        )
    check_known_hosts()

    run = _Run(
        partial(
            open_session,
            platform=platform,
            login=login,
            port=port,
            timeout=timeout,
            accept_new_host_keys=accept_new_host_keys,
        ),
        wanted,
        _prepare_targets(names, Path(output_dir)),
    )
    results: dict[str, DeviceResult] = {}

    def record(result: DeviceResult) -> None:
        """Keep a result and pass it on.

        Args:
            result (DeviceResult): One device's result.

        Returns:
            None: The result is stored for the report.

        Raises:
            None: Errors come only from the caller's own ``on_result``.
        """
        results[result.host] = result
        if on_result is not None:
            on_result(result)

    run.collect_all(workers, record)
    return CollectReport(wanted, tuple(results[name] for name in names))
