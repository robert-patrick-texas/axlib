# Copyright 2026 Robert Patrick
# SPDX-License-Identifier: Apache-2.0

"""One device: log in with netmiko, run show commands, return a capture.

netmiko knows how each platform starts a session (turn paging off, widen the
terminal, find the prompt).  This module adds what a collection needs on top:
host keys that are checked, errors that say what to do, and text laid out so
:mod:`axlib.parse.capture` can cut it back into commands.

This is the only module that imports netmiko.
:func:`axlib.collect.runner.collect` imports it when a collection starts.

Dependencies:
    ``netmiko`` (which brings paramiko): ``uv add 'axlib[collect]'``.

Example::

    from axlib.collect.device import open_session
    from axlib.collect.runner import Login

    login = Login("operator", "example-only")
    session = open_session("sw1", platform="cisco_ios", login=login)
    text, rejected = session.run(["show clock"])
    session.close()
"""

from __future__ import annotations

import contextlib
import re
import socket
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, cast

import netmiko
import paramiko
from netmiko.channel import SSHChannel
from netmiko.linux import LinuxSSH
from netmiko.ssh_dispatcher import platforms_base, ssh_dispatcher
from netmiko.vyos import VyOSSSH
from paramiko.hostkeys import HostKeyEntry, InvalidHostKey

from axlib.parse.capture import PROMPT_LINE

from .errors import CollectError, DeviceError, LoginRejectedError

if TYPE_CHECKING:
    from .runner import Login

# Seconds to wait for a device to accept the TCP connection.
CONNECT_TIMEOUT = 10.0

KNOWN_HOSTS = Path("~/.ssh/known_hosts")
# A device's name as "HashKnownHosts yes" writes it: a salt and a SHA-1 hash.
HASHED_NAME = re.compile(r"\|1(?:\|[A-Za-z0-9+/]{27}=){2}")

# What a device answers to a command it does not run, or that the AAA server
# does not let this account run.  Only these openings count: "% BGP not active"
# is a real answer to "show ip bgp summary".
REJECTION = re.compile(
    r"% (?:Invalid (?:input|command)|Incomplete command|Ambiguous command"
    r"|Unknown command|Authorization (?:failed|denied)|Permission denied"
    r"|This command is not authorized)"
    r"|Command authorization failed|syntax error|unknown command"
)


class _WatchedChannel(SSHChannel):
    """A netmiko channel that notices when the device closes the connection.

    netmiko reads a closed channel as "nothing to read yet" and waits for the
    whole read timeout.  Failing at once keeps a device that reloads from
    holding a worker, and lets Ctrl+C end a session from another thread.
    """

    def read_channel(self) -> str:
        """Read what has arrived, or fail when nothing more can arrive.

        Args:
            None: The open channel is read.

        Returns:
            str: The new text; ``""`` when the device has sent nothing yet.

        Raises:
            netmiko.ReadException: If the connection is closed.
        """
        data = super().read_channel()
        if not data and (self.remote_conn is None or self.remote_conn.closed):
            raise netmiko.ReadException("the device closed the connection")
        return data


class _WatchedDriver(netmiko.BaseConnection):
    """Put the watched channel under a netmiko driver, from the login on.

    netmiko opens the session and reads the first prompts before it returns a
    connection, so replacing the channel afterwards would be too late.
    """

    def special_login_handler(self, delay_factor: float = 1.0) -> None:
        """Replace the channel in the first step after the SSH login.

        Args:
            delay_factor (float): Passed on to the platform's own driver.

        Returns:
            None: The driver's own login step has run.

        Raises:
            netmiko.ReadException: If the device closes the connection.
        """
        self.channel = _WatchedChannel(
            cast("paramiko.Channel", self.remote_conn), self.encoding
        )
        super().special_login_handler(delay_factor)


def check_platform(platform: str, commands: Sequence[str]) -> None:
    """Refuse a platform that netmiko cannot reach over SSH, and scripts.

    Args:
        platform (str): Name such as ``cisco_ios``.
        commands (Sequence[str]): The show commands to run on it.

    Returns:
        None: The platform is known and the commands are safe on it.

    Raises:
        CollectError: If the platform is not known, or a command would run a
            script on it.  netmiko's ``..._telnet`` names are refused too:
            telnet sends the password in clear text.
    """
    if platform not in platforms_base:
        raise CollectError(
            f"unknown platform {platform!r}: use netmiko's name, such as "
            "cisco_ios, cisco_xr, cisco_nxos, arista_eos, or juniper_junos"
        )
    if issubclass(ssh_dispatcher(platform), (LinuxSSH, VyOSSSH)):
        for command in commands:
            if command.split()[0] == "sh":
                raise CollectError(
                    f"not a show command on {platform}: {command!r}. 'sh' runs a "
                    "script there, so write 'show' in full"
                )


def check_known_hosts() -> None:
    """Make sure paramiko can check host keys against the user's own file.

    paramiko takes a ``known_hosts`` it may not read for an empty one, so every
    key would look new, a changed one too.  A line it cannot decode would fail
    every device with an error that does not name the file.

    Args:
        None: ``~/.ssh/known_hosts`` is read.

    Returns:
        None: The file can be used, or there is none.

    Raises:
        CollectError: If the file cannot be read, or holds a line paramiko
            cannot decode, which includes ``@cert-authority`` lines.
    """
    try:
        # lookup() reads the hashed names, which loading the file does not.
        paramiko.HostKeys(str(KNOWN_HOSTS.expanduser())).lookup("any")
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise CollectError(f"cannot read {KNOWN_HOSTS}: {exc.strerror}") from exc
    except (ValueError, AssertionError) as exc:
        raise CollectError(
            f"cannot read {KNOWN_HOSTS}: a line is damaged, or is not UTF-8 text"
        ) from exc
    except InvalidHostKey as exc:
        raise CollectError(
            f"{KNOWN_HOSTS} has a line that paramiko cannot read: {exc.line}"
        ) from exc


def _known_hosts_name(name: str, port: int) -> str:
    """Write a device's name as ``known_hosts`` does.

    Args:
        name (str): The device's name or address.
        port (int): The SSH port.

    Returns:
        str: ``sw1``, or ``[sw1]:2222`` when the port is not the usual one.

    Raises:
        None: Only string formatting is performed.
    """
    return name if port == paramiko.config.SSH_PORT else f"[{name}]:{port}"


def _uncheckable_line(entry: str) -> int | None:
    """Find a ``known_hosts`` line for a device that paramiko passes over.

    ssh matches names without regard to case and expands ``*`` and ``?``;
    paramiko does neither, and it skips a key type it does not know.  It would
    take such a device for a new one, and a changed key for a new key.

    Args:
        entry (str): The device's name in the file, in lower case, such as
            ``sw1`` or ``[sw1]:2222``.

    Returns:
        int | None: The number of the line, or ``None`` when there is none or
            another line gives paramiko a key to compare.

    Raises:
        OSError: If the file cannot be read.
    """
    path = KNOWN_HOSTS.expanduser()
    if not path.exists():
        return None
    found = None
    text = path.read_text(encoding="utf-8", errors="replace")
    for number, line in enumerate(text.splitlines(), 1):
        for name in re.split(r"\s", line.strip())[0].split(","):
            if HASHED_NAME.fullmatch(name):
                exact = paramiko.HostKeys.hash_host(entry, name) == name
            else:
                exact = name == entry
            pattern = re.escape(name.lower()).replace(r"\*", ".*").replace(r"\?", ".")
            if exact:
                # paramiko passes over a damaged key too.
                with contextlib.suppress(paramiko.SSHException):
                    if HostKeyEntry.from_line(line.strip()):
                        return None
            if exact or re.fullmatch(pattern, entry):
                found = number
    return found


def is_rejected(output: str) -> bool:
    """Tell whether a device refused a command instead of answering it.

    Args:
        output (str): The command's output.

    Returns:
        bool: ``True`` when one of the first two lines with text is a
            rejection.  The first may be only the ``^`` that points at the
            word the device did not understand.

    Raises:
        None: Only text is inspected.

    Example:
        >>> is_rejected("     ^\\n% Invalid input detected at '^' marker.\\n")
        True
        >>> is_rejected("% BGP not active\\n")
        False
    """
    lines = [line for line in output.splitlines() if line.strip()]
    return any(REJECTION.match(line) for line in lines[:2])


def capture_prompt(prompt: str, host: str) -> str:
    """Choose the prompt to write in front of each command.

    Args:
        prompt (str): The prompt the device shows, such as ``sw1#``.
        host (str): The device's name or address, as the operator gave it.

    Returns:
        str: The device's prompt when :mod:`axlib.parse.capture` reads it as
            one, else ``HOST#``.  An IPv6 address or a one-letter name is not
            a host name there either, so it becomes ``host-...#``.

    Raises:
        None: The last form always matches.

    Example:
        >>> capture_prompt("RP/0/RSP0/CPU0:xr1#", "192.0.2.1")
        'RP/0/RSP0/CPU0:xr1#'
        >>> capture_prompt("[admin@fw1 ~]$", "fw1")
        'fw1#'
        >>> capture_prompt("fw1 $", "2001:db8::1")
        'host-2001-db8-1#'
    """
    for candidate in (prompt, f"{host}#"):
        match = PROMPT_LINE.match(candidate)
        if match and not match["command"]:
            return candidate
    return f"host-{re.sub(r'[^A-Za-z0-9.]+', '-', host)}#"


def _reason(error: BaseException) -> str:
    """Put the cause of a netmiko exception on one line.

    netmiko wraps paramiko's and the system's errors in several lines of
    general advice; the exception it was handling says what happened.

    Args:
        error (BaseException): The exception netmiko raised.

    Returns:
        str: The first line with text, or the exception's class name.

    Raises:
        None: Only exception text is read.
    """
    cause = error.__context__ or error
    text = (cause.strerror if isinstance(cause, OSError) else None) or str(cause)
    lines = (line.strip() for line in text.splitlines())
    return next(filter(None, lines), type(cause).__name__)


def _login_failure(
    error: Exception, platform: str, name: str, port: int, login: Login
) -> DeviceError:
    """Say why there is no session, and whether the password may be wrong.

    Only a failure that comes before paramiko sends the password proves nothing
    about it.  Everything else counts as a refused login: a device may close
    the connection instead of answering, or ask for the login again inside the
    session.

    Args:
        error (Exception): The exception netmiko raised.
        platform (str): netmiko's platform name.
        name (str): The device's name or address.
        port (int): The SSH port.
        login (Login): The credentials, which the text must not show.

    Returns:
        DeviceError: One line for the operator, as a ``LoginRejectedError``
            when the device may have refused the password.

    Raises:
        None: Only exceptions are inspected.
    """
    cause = error.__context__
    reason = _reason(error)
    # The reason may quote what the device printed, and some devices ask for
    # the password at a prompt of their own.
    for secret in filter(None, (login.password, login.enable)):
        reason = reason.replace(secret, "********")
    if isinstance(error, netmiko.NetmikoAuthenticationException):
        # paramiko answers a device that takes only keyboard-interactive that
        # way.  When that fails too, it reports the first refusal ("Bad
        # authentication type"), which names the wrong problem.
        if "keyboard-interactive" in getattr(cause, "allowed_types", ()):
            reason = "keyboard-interactive login failed"
        return LoginRejectedError(f"login rejected: {reason}")
    if isinstance(error, netmiko.ReadException):
        # netmiko reads from the session only after the SSH login, and waits
        # for the platform's own answers to "terminal length 0" and the like.
        return LoginRejectedError(
            f"connected, but no {platform} prompt: check --platform and the password"
        )
    standard = port == paramiko.config.SSH_PORT
    if isinstance(cause, paramiko.BadHostKeyException):
        return DeviceError(
            f"host key changed: it does not match {KNOWN_HOSTS}. If the device "
            "was replaced, remove the old key: "
            f"ssh-keygen -R '{_known_hosts_name(name, port)}'"
        )
    if "not found in known_hosts" in reason:
        command = f"ssh {name}" if standard else f"ssh -p {port} {name}"
        return DeviceError(
            f"unknown host key: run '{command}' once and check the key it shows, "
            "or use --accept-new-host-keys"
        )
    # netmiko raises this for paramiko's own errors, which come before the
    # password (no SSH banner, no common algorithm), and for a connection that
    # breaks, which can come after it.
    if isinstance(error, netmiko.NetmikoTimeoutException) and isinstance(
        cause, paramiko.SSHException
    ):
        return DeviceError(f"cannot connect: {reason}")
    return LoginRejectedError(f"login failed: {reason}. The password may be wrong")


class DeviceSession:
    """A login on one device, ready to run show commands."""

    def __init__(
        self, host: str, connection: netmiko.BaseConnection, timeout: float
    ) -> None:
        """Take over a connection that netmiko opened.

        Args:
            host (str): The device's name or address, as the operator gave it.
            connection (netmiko.BaseConnection): The open connection.
            timeout (float): Longest wait for one command's output, in seconds.

        Returns:
            None: The session is initialized in place.

        Raises:
            None: Nothing is sent to the device.
        """
        self.host = host
        self.timeout = timeout
        self._connection = connection
        self._channel = cast("paramiko.Channel", connection.remote_conn)

    def run(self, commands: Sequence[str]) -> tuple[str, tuple[str, ...]]:
        """Run the commands and lay out their output as a session log.

        Args:
            commands (Sequence[str]): Show commands, run in order.

        Returns:
            tuple[str, tuple[str, ...]]: The text of the device's file, and
                the commands the device rejected.

        Raises:
            DeviceError: If any command's output could not be read; part of a
                collection would look like a changed network.
        """
        parts = []
        rejected = []
        doing = "looking for the prompt"
        try:
            device_prompt = self._connection.find_prompt()
            prompt = capture_prompt(device_prompt, self.host)
            # netmiko looks for the prompt anywhere in the output.  A log or a
            # banner may hold "sw1#" as well, so only a prompt that is the
            # last line ends a command.
            end = rf"(?m)^{re.escape(device_prompt)}\s*\Z"
            for command in commands:
                doing = f"running {command!r}"
                output = str(
                    self._connection.send_command(
                        command, expect_string=end, read_timeout=self.timeout
                    )
                ).rstrip()
                if is_rejected(output):
                    rejected.append(command)
                body = f"{output}\n" if output else ""
                parts.append(f"{prompt}{command}\n{body}\n")
        except netmiko.ReadTimeout as exc:
            raise DeviceError(f"timed out while {doing}") from exc
        except Exception as exc:
            raise DeviceError(f"failed while {doing}: {_reason(exc)}") from exc
        return "".join([*parts, f"{prompt}\n"]), tuple(rejected)

    def enable(self) -> None:
        """Enter privileged mode, unless the session is privileged already.

        Args:
            None: The login's enable secret is used.

        Returns:
            None: The session is privileged.

        Raises:
            LoginRejectedError: If the device did not accept the secret.
        """
        try:
            self._connection.enable()
        except Exception as exc:
            # A real refusal and a slow AAA server look the same: IOS asks for
            # the secret again, and netmiko waits for a prompt.
            raise LoginRejectedError(
                "cannot enter enable mode: the device refused the enable secret "
                "or did not answer in time"
            ) from exc

    def close(self) -> None:
        """Close the connection; closing it twice does no harm.

        Args:
            None: The session's own connection is closed.

        Returns:
            None: The connection is closed.

        Raises:
            None: netmiko ignores errors while it disconnects.
        """
        # On an open channel, netmiko's disconnect() first spends two seconds
        # looking for configuration mode, which a collection never enters.  The
        # connection may be gone already, which is no error here.
        with contextlib.suppress(OSError, EOFError):
            self._channel.close()
        self._connection.disconnect()


def open_session(
    host: str,
    *,
    platform: str,
    login: Login,
    port: int = 22,
    timeout: float = 60.0,
    accept_new_host_keys: bool = False,
    on_connect: Callable[[socket.socket], None] | None = None,
) -> DeviceSession:
    """Log in to one device with a password, and enter enable mode if asked.

    Enable mode is part of the login because the AAA server may count a wrong
    enable secret toward an account lockout, as it does a wrong password.

    Args:
        host (str): Name or address.
        platform (str): netmiko's platform name.
        login (Login): The credentials.  With an enable secret, the session
            is privileged.
        port (int): SSH port.
        timeout (float): Longest wait for one command's output, in seconds.
        accept_new_host_keys (bool): Accept the key of a device that is not in
            ``~/.ssh/known_hosts``.  A key that changed is still refused.
        on_connect (Callable[[socket.socket], None] | None): Called with the
            connection before the login.  Shutting it down from another thread
            ends the login or the session within moments.

    Returns:
        DeviceSession: The session; the caller closes it.

    Raises:
        LoginRejectedError: If the device refused the login or the enable
            secret, or failed after it may have been given the password.
        DeviceError: If the device could not be reached or its host key was
            refused, so it was not given the password.
    """
    # known_hosts holds names in lower case, as ssh writes them, and paramiko
    # compares them exactly.  SW1 must find the key recorded for sw1.
    name = host.lower()
    line = _uncheckable_line(_known_hosts_name(name, port))
    if line is not None:
        raise DeviceError(
            f"cannot check the host key: line {line} of {KNOWN_HOSTS} names the "
            "device by a pattern, in upper case, or with an unknown key type. Add "
            f"a line for exactly '{_known_hosts_name(name, port)}'"
        )
    try:
        connection = socket.create_connection((name, port), CONNECT_TIMEOUT)
    except (OSError, UnicodeError) as exc:  # UnicodeError: not a possible name
        raise DeviceError(f"cannot connect: {_reason(exc)}") from exc
    if on_connect is not None:
        on_connect(connection)
    # A subclass made here because netmiko has one driver class per platform.
    driver = type("Driver", (_WatchedDriver, ssh_dispatcher(platform)), {})
    try:
        session = DeviceSession(
            host,
            driver(
                device_type=platform,
                host=name,
                port=port,
                username=login.username or "",
                password=login.password,
                secret=login.enable or "",
                sock=connection,
                conn_timeout=CONNECT_TIMEOUT,
                system_host_keys=True,
                ssh_strict=not accept_new_host_keys,
            ),
            timeout,
        )
    except Exception as exc:
        connection.close()
        raise _login_failure(exc, platform, name, port, login) from exc
    if login.enable:
        try:
            session.enable()
        except LoginRejectedError:
            session.close()
            raise
    return session
