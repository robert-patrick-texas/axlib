# Copyright 2026 Robert Patrick
# SPDX-License-Identifier: Apache-2.0

"""Ask git which files it ignores, so a site leaves private files out.

A team's repository often holds private Markdown beside the shared files, such
as status notes, that ``.gitignore`` keeps out of every commit.  A site built
from that folder must not publish them.  Git itself answers, instead of a
second reading of the ``.gitignore`` syntax here, so every rule counts: nested
``.gitignore`` files, ``.git/info/exclude``, and the user's own ignore file.
Git ignores only untracked files, so a committed file is never reported.

A folder can hold several repositories, such as a nested clone or a submodule.
Git does not apply one repository's rules to the files of another, so each file
is asked about in the nearest repository above it.  A private clone often sits
in a folder that the repository around it ignores, so that repository is asked
about the clone's folder too.  A file in no repository is ignored only when an
ignored link leads to it.  Git runs only for files and links in a repository,
so a folder without one does not need it.

Safety considerations:
    When git cannot answer, the conversion stops instead of publishing files
    that may be private.  Reading someone else's repository must not run
    commands its configuration names, so the settings that could do that are
    turned off.

Dependencies:
    Python standard library only, and ``git`` for files in a repository.

Example:
    >>> from pathlib import Path
    >>> ignored_files([Path("/no-repository-here/notes.md")], named=[])
    set()
"""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Iterable
from pathlib import Path

from .errors import Md2HtmlError

# Git sets these for the hooks it runs.  Left in place, the first four would make
# git answer for the hook's repository instead of the one that holds the files,
# and git check-ignore refuses to run with the others.
HOOK_VARIABLES = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_LITERAL_PATHSPECS",
    "GIT_GLOB_PATHSPECS",
    "GIT_NOGLOB_PATHSPECS",
    "GIT_ICASE_PATHSPECS",
)


def _repository(path: Path) -> Path | None:
    """Find the repository a file belongs to.

    Args:
        path (Path): An absolute path without symbolic links above it.

    Returns:
        Path | None: The nearest parent folder with a ``.git`` entry, which is
            a folder in a clone and a file in a submodule or a linked
            worktree; ``None`` when there is none.

    Raises:
        OSError: If a parent folder cannot be read.
    """
    return next((folder for folder in path.parents if (folder / ".git").exists()), None)


def _ask_git(repository: Path, paths: Iterable[Path]) -> set[Path]:
    """Ask one repository which of its files it ignores.

    Args:
        repository (Path): The top folder of the repository.
        paths (Iterable[Path]): Absolute paths of files in it.

    Returns:
        set[Path]: The paths git ignores.

    Raises:
        Md2HtmlError: If git is not installed or cannot answer.
        OSError: If git cannot be started.
    """
    git = shutil.which("git")
    reason = "git is not installed"
    if git is not None:
        environment = {
            name: value
            for name, value in os.environ.items()
            if name not in HOOK_VARIABLES
        }
        # Git may fetch an object missing from a partial clone, with whatever
        # SSH command the repository's configuration names.
        environment["GIT_NO_LAZY_FETCH"] = "1"
        done = subprocess.run(  # noqa: S603 - argument list, no shell
            [
                git,
                # This setting can name a program to run as git reads the index.
                "-c",
                "core.fsmonitor=false",
                "-C",
                str(repository),
                "check-ignore",
                "-z",
                "--stdin",
            ],
            # A file name is bytes that need not be UTF-8, and it may hold a
            # newline, so names are passed as bytes that end in NUL.
            input=b"".join(os.fsencode(path) + b"\0" for path in paths),
            capture_output=True,
            check=False,
            env=environment,
        )
        # Status 0 means some files are ignored, and 1 means none are.  Git also
        # gives them, with a warning, when it could not read an ignore file.
        if done.returncode in (0, 1) and not done.stderr:
            names = done.stdout.split(b"\0")
            return {Path(os.fsdecode(name)) for name in names if name}
        reason = " ".join(os.fsdecode(done.stderr).split())
    raise Md2HtmlError(
        f"cannot tell which files git ignores in {repository} "
        f"(--include-ignored converts them all without asking): {reason}"
    )


def _places(path: Path) -> set[Path]:
    """Follow a path's symbolic links, one at a time.

    Git refuses a path beyond a symbolic link, so it is asked about the places
    without one: where each link is, and where the last one leads.

    Args:
        path (Path): An existing file or folder.

    Returns:
        set[Path]: Each link met on the way, in the path itself or in another
            link, and the file or folder at the end.

    Raises:
        OSError: If a link cannot be read.
    """
    places = set()
    # The outermost link comes first, so nothing above it is a link.
    while link := next(
        (part for part in (*reversed(path.parents), path) if part.is_symlink()), None
    ):
        places.add(link.parent.resolve() / link.name)
        path = link.parent / link.readlink() / path.relative_to(link)
    return places | {path.resolve()}


def ignored_files(paths: Iterable[Path], named: Iterable[Path]) -> set[Path]:
    """Return the files and folders that git ignores.

    A symbolic link is ignored when git ignores the link or what it leads to:
    a page or a copy made from a link holds the content of the file behind it.

    A file is also ignored when its repository is in a folder that the
    repository around it ignores.  The search for repositories ends at one that
    holds a folder in ``named``.  Without that end, a home folder kept in git
    with a ``*`` rule would hide every project below it.

    Args:
        paths (Iterable[Path]): Existing files or folders, in any number of
            repositories or in none.
        named (Iterable[Path]): The folders the user asked to convert, as
            given, with their symbolic links.

    Returns:
        set[Path]: The members of ``paths`` that git ignores, as given.

    Raises:
        Md2HtmlError: If git is not installed or fails, and a path is in a
            repository.
        OSError: If a folder cannot be read or git cannot be started.
    """
    folders = {folder.resolve(): _places(folder) for folder in named}
    # No repository answers for the files of these, so the links that lead to
    # the folder decide: an ignored link hides the files behind it.
    loose = [folder for folder in folders if _repository(folder / "file") is None]
    places: dict[Path, set[Path]] = {}
    for path in paths:
        found = _places(path)
        found.update(*(folders[folder] for folder in loose if folder in path.parents))
        # Then the repositories around each place, as far as the named folder's.
        for place in list(found):
            while (place := _repository(place)) is not None and not any(
                folder.is_relative_to(place) for folder in folders
            ):
                found.add(place)
        places[path] = found
    repositories: dict[Path, set[Path]] = {}
    for place in set().union(*places.values()):
        repository = _repository(place)
        if repository is not None:
            repositories.setdefault(repository, set()).add(place)
    ignored: set[Path] = set()
    for repository, members in repositories.items():
        ignored |= _ask_git(repository, members)
    return {path for path, found in places.items() if found & ignored}
