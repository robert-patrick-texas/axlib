# Copyright 2026 Robert Patrick
# SPDX-License-Identifier: Apache-2.0

"""Tests for ``axlib.collect`` against SSH devices in this process."""

from __future__ import annotations

import io
import json
import logging
import resource
import signal
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import netmiko
import paramiko
import pytest

import axlib as ax
from axlib import secrets
from axlib.collect import (
    CollectDependencyError,
    CollectError,
    CollectReport,
    DeviceResult,
    Login,
    collect,
)
from axlib.collect import __main__ as command_line
from axlib.collect.device import capture_prompt, is_rejected
from axlib.parse import compare, parse_paths, split_capture

from .ssh_device import DROP, ENABLE_SECRET, HANG, PASSWORD, PAUSE, FakeNetwork
from .test_settings import NOT_ROOT

pytestmark = pytest.mark.usefixtures("clean_parse_environment")

LOGIN = Login("operator", PASSWORD, ENABLE_SECRET)
# A login that a device with this password does not take.
ANOTHER = "another-pass-2Wd"
CLOCK = "*10:01:02.003 UTC Tue Dec 1 2026\n"
CDP = """\
Capability Codes: R - Router, T - Trans Bridge, B - Source Route Bridge
                  S - Switch, H - Host, I - IGMP, r - Repeater, P - Phone

Device ID        Local Intrfce     Holdtme    Capability  Platform  Port ID
dist-sw-02.example.net
                 Gig 1/0/1         150             R S I  C9500-24Y Twe 1/0/3
ap-lobby         Gig 1/0/5         131              T B   C9120AXI- Gig 0

Total cdp entries displayed : 2
"""
ANSWERS = {"show clock": CLOCK, "show cdp neighbors": CDP}


@pytest.fixture
def network(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeNetwork]:
    """Hold the test's devices, home folder, and credentials."""
    fake = FakeNetwork(tmp_path / "home", monkeypatch)
    monkeypatch.setenv("NETUSER", "operator")
    monkeypatch.setenv("NETPASS", PASSWORD)
    monkeypatch.setenv("NETENABLE", ENABLE_SECRET)
    yield fake
    fake.close()


@pytest.fixture(autouse=True)
def _restore_loggers() -> Iterator[None]:
    """Undo what main() does to the loggers, for the tests that run after it."""
    loggers = [logging.getLogger(name) for name in ("netmiko", "paramiko")]
    levels = [logger.level for logger in loggers]
    yield
    for logger, level in zip(loggers, levels, strict=True):
        logger.setLevel(level)


@pytest.fixture
def out(tmp_path: Path) -> Path:
    """Name a directory that does not exist yet, as a new collection has."""
    return tmp_path / "before" / "cisco_ios"


def run(
    hosts: list[str], commands: list[str], out: Path, **options: Any
) -> CollectReport:
    """Collect from IOS devices with the usual login."""
    settings: dict[str, Any] = {"platform": "cisco_ios", "login": LOGIN, **options}
    return collect(hosts, commands, output_dir=out, **settings)


def statuses(report: CollectReport) -> dict[str, str]:
    return {result.host: result.status for result in report.results}


def wait_for_workers() -> None:
    """Wait for the threads that an interrupted run leaves behind."""
    for thread in threading.enumerate():
        if thread.name.startswith("ThreadPoolExecutor"):
            thread.join(3)
            assert not thread.is_alive()


# --- the files ---------------------------------------------------------------


def test_files_are_session_logs_that_parse_without_a_marker(
    network: FakeNetwork, out: Path
) -> None:
    devices = [network.add(name, ANSWERS) for name in ("sw1", "sw2")]

    report = run(["sw1", "sw2"], ["show clock", "show cdp neighbors"], out)

    assert report.ok
    assert all(device.hung_up.wait(5) for device in devices)
    assert [result.path for result in report.results] == [
        out / "sw1.txt",
        out / "sw2.txt",
    ]
    text = (out / "sw1.txt").read_text(encoding="utf-8")
    assert text == (f"sw1#show clock\n{CLOCK}\nsw1#show cdp neighbors\n{CDP}\nsw1#\n")
    assert [(block.host, block.command) for block in split_capture(text)] == [
        ("sw1", "show clock"),
        ("sw1", "show cdp neighbors"),
    ]
    snapshot = parse_paths([str(out)], platform="cisco_ios")
    assert snapshot.failures == ()
    neighbors = [
        result
        for result in snapshot.results
        if result.template_command == "show cdp neighbors"
    ]
    assert [result.device for result in neighbors] == ["sw1", "sw2"]
    assert [record["neighbor_name"] for record in neighbors[0].records] == [
        "dist-sw-02.example.net",
        "ap-lobby",
    ]


def test_a_neighbor_that_went_away_shows_in_the_diff(
    network: FakeNetwork, tmp_path: Path
) -> None:
    device = network.add("sw1", ANSWERS)
    run(["sw1"], ["show cdp neighbors"], tmp_path / "before")
    lines = CDP.splitlines(keepends=True)
    device.answers = {
        "show cdp neighbors": "".join(line for line in lines if "lobby" not in line)
    }
    run(["sw1"], ["show cdp neighbors"], tmp_path / "after")

    before, after = (
        parse_paths([str(tmp_path / name)], platform="cisco_ios")
        for name in ("before", "after")
    )
    (command,) = compare(before, after).differences

    assert [
        (change.kind, change.key["neighbor_name"]) for change in command.changes
    ] == [("removed", "ap-lobby")]


@pytest.mark.parametrize(
    ("platform", "prompt", "written"),
    [
        ("cisco_xr", "RP/0/RSP0/CPU0:core1#", "RP/0/RSP0/CPU0:core1#"),
        ("cisco_nxos", "leaf1# ", "leaf1#"),
        ("cisco_ios", "leaf 2#", "device#"),
    ],
)
def test_other_prompts_still_name_the_device(
    network: FakeNetwork, out: Path, platform: str, prompt: str, written: str
) -> None:
    network.add("device", ANSWERS, prompt=prompt)

    report = run(["device"], ["show clock"], out, platform=platform)

    assert report.ok, report
    text = (out / "device.txt").read_text(encoding="utf-8")
    assert text == f"{written}show clock\n{CLOCK}\n{written}\n"
    (block,) = split_capture(text)
    assert f"{block.host}#" == written.rpartition(":")[2]


def test_prompt_inside_the_output_does_not_end_the_command(
    network: FakeNetwork, out: Path
) -> None:
    log = "line 1\nsw1#configure terminal was typed by operator\nsw1# line 3\n"
    # The rest of the log arrives a moment after a line that starts like a prompt.
    answer = log.replace("operator\n", f"operator\n{PAUSE}")
    network.add("sw1", {"show logging": answer, "show clock": CLOCK})

    assert run(["sw1"], ["show logging", "show clock"], out).ok

    text = (out / "sw1.txt").read_text(encoding="utf-8")
    assert text == f"sw1#show logging\n{log}\nsw1#show clock\n{CLOCK}\nsw1#\n"


@pytest.mark.parametrize(
    ("prompt", "host", "expected"),
    [
        ("sw1#", "192.0.2.1", "sw1#"),
        ("admin@mx1>", "mx1", "admin@mx1>"),
        ("[admin@fw1 ~]$", "fw1", "fw1#"),
        ("fw1 #", "2001:db8::1", "host-2001-db8-1#"),
        ("$", "a", "host-a#"),
    ],
)
def test_capture_prompt_is_always_one_axlib_parse_reads(
    prompt: str, host: str, expected: str
) -> None:
    chosen = capture_prompt(prompt, host)

    assert chosen == expected
    (block,) = split_capture(f"{chosen}show clock\n{CLOCK}\n{chosen}\n")
    assert (block.command, block.output) == ("show clock", CLOCK)


# --- one device's failure ----------------------------------------------------


def test_rejected_command_is_kept_and_reported(network: FakeNetwork, out: Path) -> None:
    network.add("sw1", ANSWERS)

    report = run(["sw1"], ["show bogus", "show clock"], out)

    (result,) = report.results
    assert (result.status, result.rejected) == ("collected", ("show bogus",))
    assert not report.ok
    text = (out / "sw1.txt").read_text(encoding="utf-8")
    assert "% Invalid input detected at '^' marker.\n\nsw1#show clock\n" in text


@pytest.mark.parametrize(
    ("output", "rejected"),
    [
        ("     ^\n% Invalid input detected at '^' marker.\n", True),
        ("     ^\n% Invalid command at '^' marker.\n", True),
        ("% Incomplete command.\n", True),
        ('% Ambiguous command:  "show ip b"\n', True),
        ("% Unknown command or computer name\n", True),
        ("          ^\nsyntax error, expecting <command>.\n", True),
        ("          ^\nunknown command.\n", True),
        ("Command authorization failed.\n", True),
        ("% Authorization denied for command 'show clock'\n", True),
        ("% Permission denied for the role\n", True),
        ("% This command is not authorized\n", True),
        ("% BGP not active\n", False),
        ("", False),
        ("log\nmore\n% Invalid input detected at '^' marker.\n", False),
        ("Note: % Invalid input is counted\n", False),
    ],
)
def test_only_a_device_error_counts_as_rejected(output: str, *, rejected: bool) -> None:
    assert is_rejected(output) is rejected


def test_device_that_fails_part_way_gets_no_file(
    network: FakeNetwork, out: Path
) -> None:
    network.add("sw1", {**ANSWERS, "show version": DROP})
    network.add("sw2", {**ANSWERS, "show version": HANG})
    network.add("sw3", {**ANSWERS, "show version": "Version 1\n"})

    started = time.monotonic()
    report = run(
        ["sw1", "sw2", "sw3"], ["show clock", "show version"], out, timeout=0.5
    )

    assert [result.error for result in report.results] == [
        "failed while running 'show version': the device closed the connection",
        "timed out while running 'show version'",
        None,
    ]
    assert [result.host for result in report.failed] == ["sw1", "sw2"]
    assert [path.name for path in out.iterdir()] == ["sw3.txt"]
    assert time.monotonic() - started < 8


def test_closed_connection_is_noticed_before_the_timeout(
    network: FakeNetwork, out: Path
) -> None:
    network.add("sw1", {"show version": DROP})

    started = time.monotonic()
    report = run(["sw1"], ["show version"], out, timeout=60)

    assert statuses(report) == {"sw1": "failed"}
    assert time.monotonic() - started < 10


def test_file_that_appears_during_the_run_is_not_replaced(
    network: FakeNetwork, out: Path
) -> None:
    def another_run() -> str:
        (out / "sw1.txt").write_text("theirs", encoding="utf-8")
        return CLOCK

    network.add("sw1", {"show clock": another_run})

    (result,) = run(["sw1"], ["show clock"], out).results

    assert result.error == f"cannot write {out / 'sw1.txt'}: File exists"
    assert (out / "sw1.txt").read_text(encoding="utf-8") == "theirs"


def test_file_that_cannot_be_completed_is_removed(
    network: FakeNetwork, out: Path
) -> None:
    network.add("sw1", ANSWERS)
    soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)

    # The disk "fills" after ten bytes.
    resource.setrlimit(resource.RLIMIT_FSIZE, (10, hard))
    try:
        (result,) = run(["sw1"], ["show clock"], out).results
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, (soft, hard))

    assert result.error == f"cannot write {out / 'sw1.txt'}: File too large"
    assert list(out.iterdir()) == []


def test_enable_is_used_only_where_it_is_needed(
    network: FakeNetwork, out: Path
) -> None:
    network.add("sw1", ANSWERS)
    network.add("sw2", ANSWERS, privileged=True)

    assert run(["sw1", "sw2"], ["show clock"], out).ok
    assert (out / "sw1.txt").read_text(encoding="utf-8").startswith("sw1#show clock")

    login = Login("operator", PASSWORD)
    assert run(["sw1"], ["show clock"], out / "user-mode", login=login).ok
    text = (out / "user-mode" / "sw1.txt").read_text(encoding="utf-8")
    assert text.startswith("sw1>show clock")


def test_device_of_another_platform_is_named_as_such(
    network: FakeNetwork, out: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # netmiko waits 10 seconds for EOS's own "Width set to"; the test does not.
    read = netmiko.BaseConnection.read_until_pattern

    def impatient(self: netmiko.BaseConnection, *args: Any, **kwargs: Any) -> str:
        return read(self, *args, **{**kwargs, "read_timeout": 0.5})

    monkeypatch.setattr(netmiko.BaseConnection, "read_until_pattern", impatient)
    network.add("sw1", ANSWERS)

    (result,) = run(["sw1"], ["show clock"], out, platform="arista_eos").results

    assert result.error == (
        "connected, but no arista_eos prompt: check --platform and the password"
    )


def test_wrong_enable_secret_is_tried_on_one_device(
    network: FakeNetwork, out: Path
) -> None:
    device = network.add("sw1", ANSWERS)
    others = [f"sw{number}" for number in range(2, 6)]
    for name in others:
        network.add(name, ANSWERS)
    login = Login("operator", PASSWORD, "wrong-secret")

    first, *rest = run(["sw1", *others], ["show clock"], out, login=login).results

    assert first.error == (
        "cannot enter enable mode: the device refused the enable secret or did "
        "not answer in time"
    )
    assert device.commands == []
    assert device.hung_up.wait(5)
    # An AAA server may count a wrong enable secret toward a lockout too.
    assert {result.status for result in rest} == {"not-tried"}
    assert network.logins() == 1


# --- logins ------------------------------------------------------------------


def test_devices_run_in_parallel_once_a_login_was_accepted(
    network: FakeNetwork, out: Path
) -> None:
    # Neither device answers before both have been asked.
    barrier = threading.Barrier(2)

    def together() -> str:
        barrier.wait(timeout=10)
        return CLOCK

    for name in ("sw1", "sw2"):
        network.add(name, {"show clock": together})

    assert run(["sw1", "sw2"], ["show clock"], out, timeout=5).ok


def test_rejected_login_stops_before_the_account_is_locked(
    network: FakeNetwork, out: Path
) -> None:
    names = [f"sw{number}" for number in range(1, 6)]
    for name in names:
        network.add(name, ANSWERS)

    report = run(names, ["show clock"], out, login=Login("operator", "wrong"))

    assert network.logins() == 1
    first, *others = report.results
    assert (first.host, first.status) == ("sw1", "failed")
    assert first.error == "login rejected: Authentication failed."
    assert {(item.status, item.error) for item in others} == {
        ("not-tried", "not tried: sw1 did not accept the login")
    }
    assert report.failed == report.results
    assert list(out.iterdir()) == []


def test_reset_after_a_wrong_password_counts_as_a_rejected_login(
    network: FakeNetwork, out: Path
) -> None:
    for name in ("sw1", "sw2"):
        network.add(name, ANSWERS, resets=True)

    login = Login("operator", "wrong")
    report = run(["sw1", "sw2"], ["show clock"], out, login=login)

    assert statuses(report) == {"sw1": "failed", "sw2": "not-tried"}
    assert report.results[0].error == (
        "login failed: Connection reset by peer. The password may be wrong"
    )
    assert network.logins() == 1


def test_wrong_password_inside_the_session_stops_the_run(
    network: FakeNetwork, out: Path
) -> None:
    # netmiko answers such a device's own login prompts, three times here.
    controller = network.add("wlc1", asks_in_session=True)
    network.add("wlc2", asks_in_session=True)

    report = run(
        ["wlc1", "wlc2"],
        ["show clock"],
        out,
        login=Login("operator", "wrong"),
        platform="cisco_wlc",
    )

    assert statuses(report) == {"wlc1": "failed", "wlc2": "not-tried"}
    assert report.results[0].error == (
        "connected, but no cisco_wlc prompt: check --platform and the password"
    )
    assert network.logins() == len(controller.logins) == 3


def test_error_text_does_not_quote_the_password(
    network: FakeNetwork, out: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def confused(self: netmiko.BaseConnection, delay_factor: float = 1.0) -> None:
        raise ValueError(f"unexpected text: {self.password}")

    monkeypatch.setattr(netmiko.BaseConnection, "special_login_handler", confused)
    network.add("sw1", ANSWERS)

    (result,) = run(["sw1"], ["show clock"], out).results

    assert result.error == (
        "login failed: unexpected text: ********. The password may be wrong"
    )


def test_device_that_was_not_given_the_password_moves_the_check_on(
    network: FakeNetwork, out: Path
) -> None:
    network.add_unreachable("sw1")
    # An access list or a full set of terminal lines closes the connection.
    busy = network.add_silent("sw2")

    def hang_up() -> None:
        busy.accept()[0].close()

    threading.Thread(target=hang_up).start()
    network.add("sw3", ANSWERS, known=False)
    network.add("sw4", ANSWERS, password=ANOTHER)
    network.add("sw5", ANSWERS)

    names = ["nowhere", "sw1", "sw2", "sw3", "sw4", "sw5"]
    report = run(names, ["show clock"], out)

    assert statuses(report) == {
        **dict.fromkeys(names[:5], "failed"),
        "sw5": "not-tried",
    }
    errors = [result.error or "" for result in report.results]
    assert errors[0] == "cannot connect: Name or service not known"
    assert errors[1] == "cannot connect: Connection refused"
    assert errors[2].startswith("cannot connect: Error reading SSH protocol banner")
    assert errors[3].startswith("unknown host key")
    assert network.logins() == 1


def test_later_rejection_fails_only_its_own_device(
    network: FakeNetwork, out: Path
) -> None:
    network.add_unreachable("sw1")
    network.add("sw2", ANSWERS)
    network.add("sw3", ANSWERS, password=ANOTHER)
    network.add("sw4", ANSWERS)

    report = run(["sw1", "sw2", "sw3", "sw4"], ["show clock"], out)

    assert statuses(report) == {
        "sw1": "failed",
        "sw2": "collected",
        "sw3": "failed",
        "sw4": "collected",
    }


def test_keyboard_interactive_login(network: FakeNetwork, tmp_path: Path) -> None:
    device = network.add("sw1", ANSWERS, keyboard_only=True)

    assert run(["sw1"], ["show clock"], tmp_path / "one").ok

    wrong = Login("operator", "wrong")
    (result,) = run(["sw1"], ["show clock"], tmp_path / "two", login=wrong).results
    assert result.error == "login rejected: keyboard-interactive login failed"
    assert device.logins == [True, False]


# --- host keys ---------------------------------------------------------------


def test_unknown_host_key_is_refused_before_the_login(
    network: FakeNetwork, out: Path
) -> None:
    device = network.add("sw1", ANSWERS, known=False)

    (result,) = run(["sw1"], ["show clock"], out).results
    (by_address,) = run(["127.0.0.1"], ["show clock"], out, port=device.port).results

    assert result.error == (
        "unknown host key: run 'ssh sw1' once and check the key it shows, "
        "or use --accept-new-host-keys"
    )
    assert f"'ssh -p {device.port} 127.0.0.1'" in (by_address.error or "")
    assert device.logins == []


def test_new_host_key_can_be_accepted_for_one_run(
    network: FakeNetwork, out: Path
) -> None:
    network.add("sw1", ANSWERS)
    network.add("sw2", ANSWERS, known=False)
    known = network.known_hosts.read_text(encoding="utf-8")

    report = run(["sw1", "sw2"], ["show clock"], out, accept_new_host_keys=True)

    assert report.ok
    assert network.known_hosts.read_text(encoding="utf-8") == known


@pytest.mark.parametrize("accept_new_host_keys", [False, True])
@pytest.mark.parametrize("old_key", ["same type", "another type"])
def test_changed_host_key_is_always_refused(
    network: FakeNetwork, out: Path, old_key: str, *, accept_new_host_keys: bool
) -> None:
    device = network.add("sw1", ANSWERS, known=False)
    network.trust(
        "sw1",
        paramiko.ECDSAKey.generate()
        if old_key == "same type"
        else paramiko.RSAKey.generate(2048),
    )

    # known_hosts has "sw1": the name's case must not make its key look new.
    for number, name in enumerate(("sw1", "SW1")):
        (result,) = run(
            [name],
            ["show clock"],
            out / str(number),
            accept_new_host_keys=accept_new_host_keys,
        ).results
        assert result.error == (
            "host key changed: it does not match ~/.ssh/known_hosts. If the "
            "device was replaced, remove the old key: ssh-keygen -R 'sw1'"
        )
    assert device.logins == []


@NOT_ROOT
@pytest.mark.parametrize("accept_new_host_keys", [False, True])
def test_known_hosts_that_cannot_be_read_stops_the_run(
    network: FakeNetwork, out: Path, *, accept_new_host_keys: bool
) -> None:
    # paramiko would take it for an empty file, and a changed key for a new one.
    network.add("sw1", ANSWERS)
    network.known_hosts.chmod(0)

    with pytest.raises(CollectError, match=r"cannot read ~/\.ssh/known_hosts"):
        run(["sw1"], ["show clock"], out, accept_new_host_keys=accept_new_host_keys)
    assert network.logins() == 0


def test_known_hosts_line_that_paramiko_cannot_read_is_named(
    network: FakeNetwork, out: Path
) -> None:
    network.add("sw1", ANSWERS)
    with network.known_hosts.open("a", encoding="utf-8") as handle:
        handle.write("@cert-authority *.example.net ssh-ed25519 AAAA\n")

    with pytest.raises(CollectError, match="paramiko cannot read: @cert-authority"):
        run(["sw1"], ["show clock"], out)
    assert network.logins() == 0


@pytest.mark.parametrize(
    "line",
    [
        b"# caf\xe9",
        b"sw9 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5",  # the key's type and no key
        b"|1|damaged|hash KEY",
        b"|1|c2FsdA==|hash KEY",
    ],
)
def test_damaged_known_hosts_stops_the_run(
    network: FakeNetwork, out: Path, line: bytes
) -> None:
    key = network.add("sw1", ANSWERS).key
    line = line.replace(b"KEY", f"{key.get_name()} {key.get_base64()}".encode())
    network.known_hosts.write_bytes(line + b"\n")

    with pytest.raises(CollectError, match="known_hosts: a line is damaged, or is not"):
        run(["sw1"], ["show clock"], out)
    assert network.logins() == 0


@pytest.mark.parametrize(
    ("name", "kind"),
    [
        ("SW1", None),
        ("sw2,sw?", None),
        ("*", None),
        ("sw1", "ssh-dss"),
        (paramiko.HostKeys.hash_host("sw1"), "ssh-dss"),
    ],
)
def test_host_key_that_paramiko_passes_over_is_not_a_new_one(
    network: FakeNetwork,
    out: Path,
    name: str,
    kind: str | None,
) -> None:
    # ssh finds the device in each of these lines, and would refuse its key.
    device = network.add("sw1", ANSWERS, known=False)
    old = paramiko.ECDSAKey.generate()
    line = f"{name} {kind or old.get_name()} {old.get_base64()}\n"
    network.known_hosts.write_text(f"# old\n{line}", encoding="utf-8")

    def attempt() -> CollectReport:
        return run(["sw1"], ["show clock"], out, accept_new_host_keys=True)

    (result,) = attempt().results

    assert result.error == (
        "cannot check the host key: line 2 of ~/.ssh/known_hosts names the device "
        "by a pattern, in upper case, or with an unknown key type. Add a line for "
        "exactly 'sw1'"
    )
    assert device.logins == []
    network.trust("sw1", device.key)
    assert attempt().ok


def test_no_known_hosts_file_means_no_known_device(
    network: FakeNetwork, tmp_path: Path
) -> None:
    network.add("sw1", ANSWERS, known=False)

    assert not network.known_hosts.exists()
    assert not run(["sw1"], ["show clock"], tmp_path / "one").ok
    accepted = run(["sw1"], ["show clock"], tmp_path / "two", accept_new_host_keys=True)
    assert accepted.ok


# --- what is refused before any login ----------------------------------------


def test_existing_file_stops_the_run_before_any_login(
    network: FakeNetwork, out: Path
) -> None:
    for name in ("sw1", "sw2"):
        network.add(name, ANSWERS)
    out.mkdir(parents=True)
    (out / "sw2.txt").write_text("yesterday", encoding="utf-8")

    with pytest.raises(CollectError, match=r"sw2\.txt exists already"):
        run(["sw1", "sw2"], ["show clock"], out)
    assert network.logins() == 0

    # Another set of devices may share the directory.
    assert run(["sw1"], ["show clock"], out).ok
    assert (out / "sw2.txt").read_text(encoding="utf-8") == "yesterday"


@pytest.mark.parametrize(
    "command",
    [
        "reload",
        "configure terminal",
        " show clock",
        "show",
        "showx clock",
        "show clock\nreload",
        "show clock\n",
        "show clock\rreload",
        "",
    ],
)
def test_only_show_commands_run(network: FakeNetwork, out: Path, command: str) -> None:
    network.add("sw1", ANSWERS)

    with pytest.raises(CollectError, match="not a show command"):
        run(["sw1"], ["show clock", command], out)
    assert network.logins() == 0
    assert not out.exists()


@pytest.mark.parametrize(
    "host", ["", "../sw1", "a/b", "sw 1", "sw1\t", ".sw1", "-sw1", "sw1\x00", "sw1\n"]
)
def test_host_that_cannot_name_a_file_is_refused(out: Path, host: str) -> None:
    with pytest.raises(CollectError, match="as a device name"):
        run(["sw1", host], ["show clock"], out)


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"platform": "cisco_oops"}, "unknown platform 'cisco_oops'"),
        ({"platform": "cisco_ios_telnet"}, "unknown platform 'cisco_ios_telnet'"),
        ({"platform": None}, "no platform given"),
        ({"port": 0}, "port"),
        ({"port": 65536}, "port"),
        ({"workers": 0}, "workers"),
        ({"timeout": 0}, "timeout"),
        ({"login": Login(None, PASSWORD)}, r"docs/CREDENTIALS\.md"),
        ({"login": Login("operator", None)}, r"docs/CREDENTIALS\.md"),
    ],
)
def test_request_that_cannot_work_is_refused(
    network: FakeNetwork, out: Path, options: dict[str, object], message: str
) -> None:
    network.add("sw1", ANSWERS)

    with pytest.raises(CollectError, match=message):
        run(["sw1"], ["show clock"], out, **options)
    assert network.logins() == 0


def test_nothing_to_do_is_refused(out: Path) -> None:
    with pytest.raises(CollectError, match="no devices"):
        run([], ["show clock"], out)
    with pytest.raises(CollectError, match="no commands"):
        run(["sw1"], [], out)


@NOT_ROOT
def test_output_directory_that_cannot_be_written_is_refused(
    network: FakeNetwork, out: Path
) -> None:
    network.add("sw1", ANSWERS)
    out.mkdir(parents=True, mode=0o555)

    with pytest.raises(CollectError, match=r"cannot use .*: Permission denied"):
        run(["sw1"], ["show clock"], out)
    assert network.logins() == 0


def test_sh_is_refused_where_it_runs_a_script(network: FakeNetwork, out: Path) -> None:
    network.add("sw1", ANSWERS)

    for platform in ("linux", "vyos"):
        with pytest.raises(CollectError, match="'sh' runs a script there"):
            run(["sw1"], ["sh cleanup"], out, platform=platform)
    assert network.logins() == 0
    assert run(["sw1"], ["sh clock"], out).results[0].status == "collected"


def test_output_directory_that_cannot_be_made_is_refused(
    network: FakeNetwork, tmp_path: Path
) -> None:
    network.add("sw1", ANSWERS)
    (tmp_path / "file").write_text("", encoding="utf-8")

    with pytest.raises(CollectError, match="cannot use"):
        run(["sw1"], ["show clock"], tmp_path / "file")
    assert network.logins() == 0


# --- the command line --------------------------------------------------------


def test_command_line_reads_lists_and_reports_each_device(
    network: FakeNetwork,
    out: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    network.add("sw1", ANSWERS)
    network.add("sw2", ANSWERS)
    network.add_unreachable("sw3")
    monkeypatch.setenv("AXLIB_TEXTFSM_PLATFORM", "cisco_ios")
    monkeypatch.setattr(sys, "stdin", io.StringIO("# access\n\n  sw2  \nsw1\nsw3\n"))
    commands = tmp_path / "commands.txt"
    commands.write_text("# neighbors\nshow cdp neighbors\n\n", encoding="utf-8")

    lists = ["--commands", str(commands), "--hosts", "-"]
    status = command_line.main(["-o", str(out), "-c", "show clock", *lists, "sw1"])

    captured = capsys.readouterr()
    assert status == 1
    assert sorted(captured.out.splitlines()) == [
        f"sw1: 2 commands -> {out / 'sw1.txt'}",
        f"sw2: 2 commands -> {out / 'sw2.txt'}",
    ]
    problem, summary = captured.err.splitlines()
    assert problem.startswith("sw3: cannot connect: ")
    assert summary == "3 devices: 2 collected, 1 failed"
    assert network.devices["sw1"].commands == ["show clock", "show cdp neighbors"]


def test_command_line_exit_status(
    network: FakeNetwork, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    network.add("sw1", ANSWERS)
    arguments = ["-p", "cisco_ios", "-o", str(tmp_path / "one"), "sw1", "-c"]

    assert command_line.main([*arguments, "show clock"]) == 0
    assert capsys.readouterr().err == "1 device: 1 collected, 0 failed\n"

    # The file of the first run is in the way of the second.
    assert command_line.main([*arguments, "show clock"]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith("axlib collect: ")
    assert "exists already" in captured.err

    arguments[3] = str(tmp_path / "two")
    assert command_line.main([*arguments, "show bogus"]) == 1
    assert capsys.readouterr().err == (
        "sw1: rejected: show bogus\n"
        "1 device: 1 collected, 0 failed, 1 command rejected\n"
    )


@pytest.mark.parametrize("option", [[], ["--json"]])
def test_report_that_cannot_be_printed_does_not_stop_the_run(
    network: FakeNetwork,
    out: Path,
    monkeypatch: pytest.MonkeyPatch,
    option: list[str],
) -> None:
    for name in ("sw1", "sw2"):
        network.add(name, ANSWERS)
    arguments = [*option, "-p", "cisco_ios", "-o", str(out), "-c", "show clock"]

    with Path("/dev/full").open("w", encoding="utf-8") as full:
        monkeypatch.setattr(sys, "stdout", full)
        status = command_line.main([*arguments, "sw1", "sw2"])

    assert status == 1
    assert sorted(path.name for path in out.iterdir()) == ["sw1.txt", "sw2.txt"]


def test_list_that_cannot_be_read_stops_the_run(
    network: FakeNetwork,
    out: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    network.add("sw1", ANSWERS)
    arguments = ["-p", "cisco_ios", "-o", str(out), "sw1"]

    missing = str(tmp_path / "missing.txt")
    assert command_line.main([*arguments, "--commands", missing]) == 2
    assert f"axlib collect: cannot read {missing}: " in capsys.readouterr().err
    (tmp_path / "binary").write_bytes(b"show \xff")
    assert command_line.main([*arguments, "--commands", str(tmp_path / "binary")]) == 2
    assert network.logins() == 0


def test_json_report(
    network: FakeNetwork,
    out: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    network.add("sw1", ANSWERS)
    network.add("sw2", ANSWERS)
    monkeypatch.setenv("NETPASS", "wrong")

    status = command_line.main(
        ["--json", "-p", "cisco_ios", "-o", str(out), "-c", "show clock", "sw1", "sw2"]
    )

    captured = capsys.readouterr()
    assert status == 1
    assert json.loads(captured.out) == {
        "commands": ["show clock"],
        "devices": [
            {
                "host": "sw1",
                "status": "failed",
                "file": None,
                "rejected": [],
                "error": "login rejected: Authentication failed.",
            },
            {
                "host": "sw2",
                "status": "not-tried",
                "file": None,
                "rejected": [],
                "error": "not tried: sw1 did not accept the login",
            },
        ],
    }
    assert captured.err.endswith("2 devices: 0 collected, 1 failed, 1 not tried\n")


def test_missing_credentials_name_the_guide(
    network: FakeNetwork,
    out: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    network.add("sw1", ANSWERS)
    for name in ("NETUSER", "NETPASS", "NETENABLE"):
        monkeypatch.delenv(name)
    services: list[str | None] = []

    def no_record(**values: str | None) -> dict[str, str | None]:
        services.append(values["service"])
        return dict.fromkeys(("netuser", "netpass", "netenable"))

    monkeypatch.setattr(secrets, "readkeyring", no_record)
    arguments = ["-p", "cisco_ios", "-o", str(out), "-c", "show clock", "sw1"]
    status = command_line.main(["--service", "noc", *arguments])

    assert status == 2
    assert "docs/CREDENTIALS.md" in capsys.readouterr().err
    assert services[0] == "noc"
    assert network.logins() == 0


@pytest.mark.parametrize("option", ["--json", "--accept-new-host-keys"])
def test_secrets_are_never_shown(
    network: FakeNetwork,
    out: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    *,
    option: str,
) -> None:
    network.add("sw1", ANSWERS)
    network.add("sw2", {"show clock": DROP})
    network.add("sw3", ANSWERS, password=ANOTHER)
    caplog.set_level(logging.DEBUG)

    def collect_from_here(*args: Any, **options: Any) -> CollectReport:
        # Connections of earlier tests may end, and log it, until main() has
        # set the loggers, so only what comes after that counts.
        caplog.clear()
        return collect(*args, **options)

    monkeypatch.setattr(command_line, "collect", collect_from_here)
    arguments = [option, "-p", "cisco_ios", "-o", str(out), "-c", "show clock"]

    assert command_line.main([*arguments, "sw1", "sw2", "sw3"]) == 1

    captured = capfd.readouterr()
    assert "3 devices: 1 collected, 2 failed" in captured.err
    # Outside pytest, Python would print these records on the operator's screen.
    assert not [
        record
        for record in caplog.records
        if record.name.startswith(("netmiko", "paramiko"))
    ]
    files = "".join(path.read_text(encoding="utf-8") for path in out.iterdir())
    shown = captured.out + captured.err + caplog.text + files + repr(LOGIN)
    assert PASSWORD not in shown
    assert ENABLE_SECRET not in shown


def test_missing_extra_names_the_install_command(
    network: FakeNetwork,
    out: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    network.add("sw1", ANSWERS)
    # A None entry in sys.modules makes the import raise ImportError.
    monkeypatch.setitem(sys.modules, "netmiko", None)
    monkeypatch.delitem(sys.modules, "axlib.collect.device")

    with pytest.raises(CollectDependencyError, match=r"uv add 'axlib\[collect\]'"):
        run(["sw1"], ["show clock"], out)
    arguments = ["-p", "cisco_ios", "-o", str(out), "-c", "show clock", "sw1"]
    assert command_line.main(arguments) == 2
    assert "uv add 'axlib[collect]'" in capsys.readouterr().err
    with pytest.raises(SystemExit) as stopped:
        command_line.main(["--help"])
    assert stopped.value.code == 0
    assert network.logins() == 0


# --- Ctrl+C ------------------------------------------------------------------


def test_interrupt_ends_open_sessions_and_keeps_finished_files(
    network: FakeNetwork, out: Path
) -> None:
    network.add("sw1", ANSWERS)
    asked = threading.Event()

    def never() -> str:
        asked.set()
        return HANG

    hanging = network.add("sw2", {"show clock": never})
    waiting = network.add("sw3", ANSWERS)

    def interrupt(result: DeviceResult) -> None:
        # Stands for Ctrl+C, which Python raises in the main thread.
        assert result.host == "sw1"
        assert asked.wait(10)
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        # One worker for sw1 and sw2, which leaves sw3 in the queue.
        run(["sw1", "sw2", "sw3"], ["show clock"], out, workers=1, on_result=interrupt)

    assert hanging.hung_up.wait(5)
    wait_for_workers()
    assert waiting.connections == 0
    assert [path.name for path in out.iterdir()] == ["sw1.txt"]


@pytest.mark.parametrize("logged_in", [False, True])
def test_interrupt_ends_a_login_in_progress(
    network: FakeNetwork, out: Path, *, logged_in: bool
) -> None:
    network.add("sw1", ANSWERS)
    if logged_in:
        slow = network.add("sw2", ANSWERS, mute=True)
    else:
        listener = network.add_silent("sw2")

    connections = []  # a connection that nothing refers to would be closed

    def interrupt(result: DeviceResult) -> None:
        if logged_in:
            while not slow.logins:
                time.sleep(0.01)
        else:
            connections.append(listener.accept())
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        run(["sw1", "sw2"], ["show clock"], out, on_result=interrupt)

    # Python waits for these threads before it exits.
    wait_for_workers()


def test_interrupt_is_one_line_on_the_command_line(
    out: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def interrupted(*args: object, **kwargs: object) -> CollectReport:
        raise KeyboardInterrupt

    monkeypatch.setattr(command_line, "collect", interrupted)

    handler = signal.getsignal(signal.SIGINT)
    try:
        assert command_line.main(["-o", str(out), "-c", "show clock", "sw1"]) == 130
        # The next Ctrl+C ends the process without a traceback.
        assert signal.getsignal(signal.SIGINT) == signal.SIG_DFL
    finally:
        signal.signal(signal.SIGINT, handler)
    assert capsys.readouterr().err.splitlines()[-1] == (
        "axlib collect: interrupted; the files written are complete"
    )


def test_the_documented_script_works(
    network: FakeNetwork, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    network.add("sw1", ANSWERS)
    network.add_unreachable("sw2")

    user, password, enable = ax.getkeys()
    report = collect(
        ["sw1", "sw2"],
        ["show cdp neighbors"],
        platform="cisco_ios",
        output_dir="before",
        login=Login(user, password, enable),
    )

    assert [result.host for result in report.failed] == ["sw2"]
    assert (tmp_path / "before" / "sw1.txt").is_file()
    # A script's logging is its own; only the command line turns loggers off.
    assert logging.getLogger("paramiko").level == logging.NOTSET
