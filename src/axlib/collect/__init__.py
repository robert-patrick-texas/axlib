# Copyright 2026 Robert Patrick
# SPDX-License-Identifier: Apache-2.0

"""Collect show-command output from many devices, one text file per device.

:func:`collect` logs in to each device over SSH with netmiko, runs a list of
show commands, and writes what the device printed to ``DIR/HOST.txt``.  Each
command follows the device's own prompt, as in a terminal session log, so
:mod:`axlib.parse` reads the files with no extra options.  Collect before and
after a maintenance window, then compare with ``axlib parse diff``.

This is one way to collect; karvi is another (``docs/KARVI.md``).

The modules:

* :mod:`axlib.collect.runner` checks the request, logs in to the devices,
  writes the files, and reports what happened.
* :mod:`axlib.collect.device` talks to one device through netmiko.
* :mod:`axlib.collect.errors` holds the exceptions.

Names are loaded lazily, like :mod:`axlib.parse`, and netmiko is imported only
when a collection starts, so ``axlib collect --help`` works without it.

Dependencies:
    ``netmiko``: ``uv add 'axlib[collect]'``.

Example::

    import axlib as ax
    from axlib.collect import Login, collect

    user, password, enable = ax.getkeys()
    report = collect(
        ["sw1", "sw2"],
        ["show cdp neighbors"],
        platform="cisco_ios",
        output_dir="before",
        login=Login(user, password, enable),
    )
    for result in report.failed:
        print(result.host, result.error)
"""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING

from .errors import CollectDependencyError, CollectError

if TYPE_CHECKING:
    from .runner import CollectReport, DeviceResult, Login, collect

__all__ = [
    "CollectDependencyError",
    "CollectError",
    "CollectReport",
    "DeviceResult",
    "Login",
    "collect",
]

_LAZY_EXPORTS = {
    "CollectReport": ".runner",
    "DeviceResult": ".runner",
    "Login": ".runner",
    "collect": ".runner",
}


def __getattr__(name: str) -> object:
    """Load an export from its module the first time it is used.

    Args:
        name (str): Name requested from :mod:`axlib.collect`.

    Returns:
        object: The class or function.

    Raises:
        AttributeError: If ``name`` is not a package export.
        ImportError: If the implementing module cannot be imported.
    """
    module_name = _LAZY_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module_name, __name__), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    """Show lazy exports during interactive exploration.

    Args:
        None: Python calls this function without arguments.

    Returns:
        list[str]: Sorted module attributes including lazy exports.

    Raises:
        None: Set and list operations are deterministic.
    """
    return sorted(set(globals()) | set(__all__))
