# Copyright 2026 Robert Patrick
# SPDX-License-Identifier: Apache-2.0

"""Exceptions raised while collecting show-command output from devices.

Every exception derives from :class:`CollectError`.  :func:`axlib.collect.collect`
raises one only when nothing was tried: a command that is not a show command,
missing credentials, or an output file that already exists.  A device that
fails is not an exception, because the other devices' files are still worth
having: it is a :class:`~axlib.collect.runner.DeviceResult` with an ``error``.

Dependencies:
    Python standard library only.

Example:
    >>> from axlib.collect.errors import CollectDependencyError, CollectError
    >>> issubclass(CollectDependencyError, CollectError)
    True
"""

from __future__ import annotations

# One spelling of the install hint, used by every message that needs it.
INSTALL_HINT = "uv add 'axlib[collect]'"


class CollectError(Exception):
    """Base class for every :mod:`axlib.collect` error.

    Raised directly for a collection that cannot start as asked.
    """


class CollectDependencyError(CollectError):
    """The netmiko package (the ``collect`` extra) is not installed."""


class DeviceError(CollectError):
    """One device failed; :func:`axlib.collect.collect` reports its text."""


class LoginRejectedError(DeviceError):
    """A device did not accept the login or the enable secret."""
