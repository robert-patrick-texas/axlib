# Copyright 2026 Robert Patrick
# SPDX-License-Identifier: Apache-2.0

"""A small SSH device for tests: a Cisco-like command line on 127.0.0.1.

It speaks real SSH through paramiko's server side, so the tests of
``axlib.collect`` cover the login, the host key check, and the terminal
session, not a stand-in for netmiko.  It holds no network code of its own
beyond that: it knows the commands a test gives it, ``enable``, and the
``terminal ...`` commands netmiko sends when a session starts.
"""

from __future__ import annotations

import socket
import struct
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any

import paramiko
import pytest

PASSWORD = "login-pass-7Qx"  # noqa: S105 - only this test device takes it.
ENABLE_SECRET = "enable-pass-9Zk"  # noqa: S105 - the same.

# Answers with a meaning of their own.
HANG = "(the command never finishes)"
DROP = "(the connection drops part way through the output)"
# Inside an answer: the device takes a moment before it sends the rest.
PAUSE = "(pause)"

INVALID_INPUT = "          ^\n% Invalid input detected at '^' marker.\n\n"

Answer = str | Callable[[], str]


class _Connection(paramiko.ServerInterface):
    """What the device allows on one connection."""

    def __init__(self, device: FakeDevice, client: socket.socket) -> None:
        self.device = device
        self.client = client

    def get_allowed_auths(self, username: str) -> str:
        return "keyboard-interactive" if self.device.keyboard_only else "password"

    def _check(self, password: str) -> int:
        accepted = password == self.device.password
        self.device.logins.append(accepted)
        if not accepted and self.device.resets:
            # A linger time of zero makes close() send a TCP reset.
            linger = struct.pack("ii", 1, 0)
            self.client.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)
            self.client.close()
        return paramiko.AUTH_SUCCESSFUL if accepted else paramiko.AUTH_FAILED

    def check_auth_password(self, username: str, password: str) -> int:
        if self.device.keyboard_only:
            return paramiko.AUTH_FAILED
        if self.device.asks_in_session:
            return paramiko.AUTH_SUCCESSFUL
        return self._check(password)

    def check_auth_interactive(
        self, username: str, submethods: str
    ) -> paramiko.InteractiveQuery:
        return paramiko.InteractiveQuery("", "", ("Password: ", False))

    def check_auth_interactive_response(self, responses: list[str]) -> int:
        return self._check(responses[0])

    def check_channel_request(self, kind: str, chanid: int) -> int:
        return paramiko.OPEN_SUCCEEDED

    def check_channel_pty_request(self, *args: object) -> bool:
        return True

    def check_channel_shell_request(self, channel: paramiko.Channel) -> bool:
        threading.Thread(target=self.device.shell, args=(channel,), daemon=True).start()
        return True


class FakeDevice:
    """One device.

    Attributes:
        logins: Every password the device was given: whether it was right.
        commands: Every command it ran, without those that set up a session.
        connections: How many times a client connected.
        hung_up: Set when a client's session has ended.
    """

    def __init__(
        self,
        name: str,
        answers: Mapping[str, Answer],
        *,
        password: str = PASSWORD,
        privileged: bool = False,
        keyboard_only: bool = False,
        resets: bool = False,
        asks_in_session: bool = False,
        mute: bool = False,
        prompt: str | None = None,
    ) -> None:
        self.name = name
        self.answers = answers
        self.password = password
        self.privileged = privileged
        self.keyboard_only = keyboard_only
        self.resets = resets  # the connection, instead of refusing a login
        self.asks_in_session = asks_in_session  # like a wireless controller
        self.mute = mute  # after the login
        self.prompt = prompt
        self.key: paramiko.PKey = paramiko.ECDSAKey.generate()
        self.logins: list[bool] = []
        self.commands: list[str] = []
        self.connections = 0
        self.hung_up = threading.Event()
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port: int = self._listener.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def close(self) -> None:
        """Stop answering new connections."""
        self._listener.close()

    def _accept(self) -> None:
        while True:
            try:
                client, _ = self._listener.accept()
            except OSError:
                return  # close() was called
            self.connections += 1
            transport = paramiko.Transport(client)
            transport.add_server_key(self.key)
            # With an event, this returns at once and the transport's own
            # thread does the rest.
            transport.start_server(
                event=threading.Event(), server=_Connection(self, client)
            )

    def shell(self, channel: paramiko.Channel) -> None:
        """Answer one terminal session until the client hangs up."""
        try:
            self._answer_lines(channel)
        except (OSError, EOFError):
            pass  # the client closed the connection while the device wrote
        finally:
            self.hung_up.set()

    def _ask_login(self, send: Callable[[str], None], lines: Iterator[str]) -> bool:
        """Ask for the login up to three times, as a wireless controller does."""
        for _ in range(3):
            send("\nUser: ")
            next(lines, None)
            send("Password: ")
            self.logins.append(next(lines, "").strip() == self.password)
            if self.logins[-1]:
                return True
        return False

    def _answer_lines(self, channel: paramiko.Channel) -> None:
        def send(text: str) -> None:
            channel.sendall(text.replace("\n", "\r\n").encode())

        privileged = self.privileged
        lines = iter(channel.makefile("r"))
        if self.mute:
            for _ in lines:
                pass
            return
        if self.asks_in_session and not self._ask_login(send, lines):
            channel.get_transport().close()
            return
        send("\nAuthorized use only\n")
        while True:
            send(self.prompt or f"{self.name}{'#' if privileged else '>'}")
            line = next(lines, None)
            if line is None:
                return
            command = line.strip()
            send(f"{command}\n")
            if command == "enable":
                send("Password: ")
                secret = next(lines, "").strip()
                privileged = secret == ENABLE_SECRET
                # A careless device: it shows the secret as it is typed, so the
                # tests notice if that ever reaches a file or a message.
                send(f"{secret}\n" if privileged else f"{secret}\n% Access denied\n\n")
            elif command and not command.startswith("terminal "):
                self.commands.append(command)
                answer = self.answers.get(command, INVALID_INPUT)
                text = answer if isinstance(answer, str) else answer()
                if text == DROP:
                    send("the first line\n")
                    channel.get_transport().close()
                    return
                if text == HANG:
                    send("the first line\n")
                    next(lines, None)
                    return
                for number, part in enumerate(text.split(PAUSE)):
                    time.sleep(0.1 * bool(number))
                    send(part)


class FakeNetwork:
    """Devices by name, with the test's own home folder and ``known_hosts``.

    Every device listens on 127.0.0.1 with a port the system picked, and names
    resolve to those ports, so tests use names such as ``sw1`` and port 22.
    """

    def __init__(self, home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.known_hosts = home / ".ssh" / "known_hosts"
        self.known_hosts.parent.mkdir(parents=True)
        self.devices: dict[str, FakeDevice] = {}
        self._ports: dict[str, int] = {}
        self._listeners: list[socket.socket] = []
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setattr(socket, "getaddrinfo", self._resolve)

    def _resolve(self, host: str, port: int, *args: object) -> list[tuple]:
        if host != "127.0.0.1" and host not in self._ports:
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        address = ("127.0.0.1", self._ports.get(host, port))
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", address)]

    def add(
        self,
        name: str,
        answers: Mapping[str, Answer] | None = None,
        *,
        known: bool = True,
        **options: Any,
    ) -> FakeDevice:
        """Start a device; ``known`` puts its key in ``known_hosts``."""
        device = FakeDevice(name, answers or {}, **options)
        self.devices[name] = device
        self._ports[name] = device.port
        if known:
            self.trust(name, device.key)
        return device

    def add_unreachable(self, name: str) -> None:
        """Give a name to a port where nothing listens."""
        with socket.create_server(("127.0.0.1", 0)) as listener:
            self._ports[name] = listener.getsockname()[1]

    def add_silent(self, name: str) -> socket.socket:
        """Give a name to a port that takes connections but never speaks SSH."""
        listener = socket.create_server(("127.0.0.1", 0))
        self._listeners.append(listener)
        self._ports[name] = listener.getsockname()[1]
        return listener

    def trust(self, name: str, key: paramiko.PKey) -> None:
        """Record a host key as ``ssh`` would."""
        with self.known_hosts.open("a", encoding="utf-8") as handle:
            handle.write(f"{name} {key.get_name()} {key.get_base64()}\n")

    def logins(self) -> int:
        """Count the passwords tried on all the devices together."""
        return sum(len(device.logins) for device in self.devices.values())

    def close(self) -> None:
        """Stop every device."""
        for device in self.devices.values():
            device.close()
        for listener in self._listeners:
            listener.close()
