# Copyright 2026 Robert Patrick
# SPDX-License-Identifier: Apache-2.0

"""Tests for leaving files that git ignores out of converted pages.

The repositories are real ones in temporary folders, so the tests check git's
own answers.  Tests that need git are skipped where it is not installed.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from axlib.md2html import Md2HtmlError, build_site, convert_paths
from axlib.md2html.__main__ import main
from axlib.md2html.gitignore import ignored_files

GIT = shutil.which("git")
needs_git = pytest.mark.skipif(GIT is None, reason="git is not installed")


@pytest.fixture(autouse=True)
def clean_git_environment(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hide the developer's git settings, and those of a hook, from the tests."""
    for name in [name for name in os.environ if name.startswith("GIT_")]:
        monkeypatch.delenv(name)
    home = str(tmp_path_factory.mktemp("home"))
    monkeypatch.setenv("HOME", home)
    monkeypatch.setenv("XDG_CONFIG_HOME", home)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def git(folder: Path, *arguments: str) -> None:
    subprocess.run(  # noqa: S603 - fixed program, no shell
        [str(GIT), "-C", str(folder), *arguments], check=True, capture_output=True
    )


def make_repository(folder: Path, ignore: str) -> Path:
    write(folder / ".gitignore", ignore)
    git(folder, "init", "--quiet", "--template=")
    return folder


def names(folder: Path, **options: bool) -> list[str]:
    site = build_site([folder], recursive=True, **options)
    return [page.name for page in site.pages]


@needs_git
def test_folder_leaves_out_ignored_files_but_not_tracked_ones(tmp_path: Path) -> None:
    folder = make_repository(tmp_path / "notes", "private/\n*.local.md\n")
    write(folder / "a.md", "# A\n")
    write(folder / "b.local.md", "# B\n")
    write(folder / "tracked.local.md", "# Tracked\n")
    write(folder / "private" / "c.md", "# C\n")
    git(folder, "add", "--force", "tracked.local.md")

    site = build_site([folder], recursive=True)

    assert [page.name for page in site.pages] == ["a.md", "tracked.local.md"]
    assert site.skipped == (folder / "b.local.md", folder / "private" / "c.md")
    assert names(folder, include_ignored=True) == [
        "a.md",
        "b.local.md",
        "private/c.md",
        "tracked.local.md",
    ]
    # A folder below the top of the repository follows the same rules.
    with pytest.raises(Md2HtmlError, match="no Markdown files found except 1 file "):
        build_site([folder / "private"])


@needs_git
def test_file_named_on_the_command_line_is_converted(tmp_path: Path) -> None:
    folder = make_repository(tmp_path, "*.md\n")
    named = write(folder / "named.md", "# Named\n")
    found = write(folder / "found.md", "# Found\n")

    site = build_site([folder, named])

    assert [page.name for page in site.pages] == ["named.md"]
    assert site.skipped == (found,)


@needs_git
def test_each_repository_answers_for_its_own_files(tmp_path: Path) -> None:
    write(tmp_path / "loose.md", "# In no repository\n")
    outer = make_repository(tmp_path / "outer", "outer.md\n")
    # A submodule has a .git file instead of a folder, as made here.
    inner = make_repository(outer / "inner", "inner.md\n")
    git(inner, "init", "--quiet", f"--separate-git-dir={tmp_path / 'inner.git'}")
    for folder in (outer, inner):
        write(folder / "outer.md", "# Outer\n")
        write(folder / "inner.md", "# Inner\n")

    assert (inner / ".git").is_file()
    assert names(tmp_path) == ["loose.md", "outer/inner/outer.md", "outer/inner.md"]


@needs_git
def test_file_names_with_spaces_and_other_letters(tmp_path: Path) -> None:
    folder = make_repository(tmp_path, "* plan.md\né*.md\n:*.md\n")
    write(folder / "été.md", "# Été\n")
    write(folder / "my plan.md", "# Plan\n")
    # Git reads a leading colon in a relative path as special syntax.
    write(folder / ":x.md", "# X\n")
    write(folder / "naïve notes.md", "# Kept\n")
    # A name in Latin-1, as an old share may hold, is not valid UTF-8.
    write(folder / os.fsdecode(b"\xe9 plan.md"), "# Old\n")

    site = build_site([folder])

    assert [page.name for page in site.pages] == ["naïve notes.md"]
    assert len(site.skipped) == 4


@needs_git
def test_symbolic_links_do_not_stop_the_conversion(tmp_path: Path) -> None:
    folder = make_repository(tmp_path / "notes", "private/\nignored-link.md\n")
    private = write(folder / "private" / "c.md", "# C\n")
    shared = write(folder / "shared" / "d.md", "# D\n")
    outside = write(tmp_path / "outside.md", "# In no repository\n")
    (folder / "to-outside.md").symlink_to(outside)
    (folder / "to-private.md").symlink_to(private)
    (folder / "to-shared.md").symlink_to(shared)
    (folder / "ignored-link.md").symlink_to(shared)
    (folder / "linked").symlink_to(folder / "private")

    # A page holds the content of the file behind a link, so a link to a
    # private file is left out too.
    assert names(folder) == ["shared/d.md", "to-outside.md", "to-shared.md"]
    # Git itself refuses a path beyond a symbolic link.
    beyond = folder / "linked" / "c.md"
    assert ignored_files([beyond, shared], named=[folder]) == {beyond}


@needs_git
def test_files_behind_an_ignored_link_are_left_out(tmp_path: Path) -> None:
    folder = make_repository(tmp_path / "notes", "data\nmiddle.md\n")
    write(tmp_path / "outside" / "key.txt", "private")
    write(tmp_path / "outside" / "n.md", "# Private\n")
    (folder / "data").symlink_to("../outside")
    (folder / "middle.md").symlink_to("../outside/n.md")
    (folder / "by-folder.md").symlink_to("data/n.md")
    (folder / "by-link.md").symlink_to("middle.md")
    write(folder / "a.md", "# A\n\n[key](data/key.txt) [page](data/n.md)\n")

    site = build_site([folder], output_dir=tmp_path / "site")

    assert [page.name for page in site.pages] == ["a.md"]
    assert site.assets == ()
    assert len(site.problems) == 2

    # The link itself may be named, as the folder or on the way to a file.
    with pytest.raises(Md2HtmlError, match="no Markdown files found except 1 file "):
        build_site([folder / "data"])
    write(tmp_path / "outside" / "n.md", "# Private\n\n[key](key.txt)\n")
    assert build_site([folder / "data" / "n.md"], output_dir="site").assets == ()
    # A folder that has a repository of its own is judged by that one.
    make_repository(tmp_path / "outside", "")
    assert names(folder / "data") == ["n.md"]


@needs_git
def test_clone_in_an_ignored_folder_is_left_out(tmp_path: Path) -> None:
    # A home folder may be a repository that ignores everything in it.
    outer = make_repository(make_repository(tmp_path, "*\n") / "outer", "/private/\n")
    clone = make_repository(outer / "private" / "clone", "")
    write(clone / "plan.md", "# Plan\n\n[key](key.txt)\n")
    write(clone / "key.txt", "private")
    git(clone, "add", ".")
    write(outer / "a.md", "# A\n\n[key](private/clone/key.txt)\n")

    site = build_site([outer], recursive=True, output_dir=tmp_path / "site")

    assert [page.name for page in site.pages] == ["a.md"]
    assert site.skipped == (clone / "plan.md",)
    assert site.assets == ()
    # The clone answers for itself when it is the folder that is named.
    site = build_site([outer, clone], output_dir=tmp_path / "site")
    assert [page.name for page in site.pages] == ["a.md", "private/clone/plan.md"]
    assert site.assets == ("private/clone/key.txt",)


@needs_git
def test_linked_files_that_git_ignores_are_not_copied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    folder = make_repository(tmp_path / "notes", "private/\nstatus.md\n")
    write(folder / "status.md", "# Private\n")
    write(folder / "private" / "key.txt", "private")
    write(folder / "net.svg", "<svg/>")
    (folder / "linked").symlink_to(folder / "private")
    write(
        folder / "a.md",
        "# A\n\n[status](status.md)\n\n[key](private/key.txt)\n\n"
        "[linked](linked/key.txt)\n\n[folder](private/)\n\n![net](net.svg)\n",
    )

    copied = convert_paths([folder], tmp_path / "site")

    assert [(p.line, p.message) for p in copied.problems] == [
        (3, "notes/status.md is ignored by git, so it is not copied"),
        (5, "notes/private/key.txt is ignored by git, so it is not copied"),
        (7, "notes/linked/key.txt is ignored by git, so it is not copied"),
        (9, "notes/private is ignored by git, so it is not copied"),
    ]
    assert copied.copied == (tmp_path / "site" / "net.svg",)
    assert not (tmp_path / "site" / "status.md").exists()
    # Beside the Markdown nothing is copied, and the links work as written.
    assert build_site([folder]).problems == ()

    everything = build_site([folder], output_dir="site", include_ignored=True)
    assert everything.assets == ("private/key.txt", "linked/key.txt", "net.svg")


def test_git_is_not_needed_outside_a_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", "")
    write(tmp_path / "a.md", "# A\n\n![net](net.svg)\n")
    write(tmp_path / "net.svg", "<svg/>")

    report = convert_paths([tmp_path], tmp_path / "site")

    assert len(report.copied) == 1
    assert report.skipped == ()


def test_repository_without_git_installed_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", "")
    (tmp_path / ".git").mkdir()
    write(tmp_path / "a.md", "# A\n")

    with pytest.raises(Md2HtmlError, match=r"--include-ignored .*git is not installed"):
        build_site([tmp_path])
    assert names(tmp_path, include_ignored=True) == ["a.md"]


@needs_git
def test_git_failure_is_an_error_with_the_reason(tmp_path: Path) -> None:
    write(tmp_path / ".git", "gitdir: /nonexistent/axlib-tests\n")
    write(tmp_path / "a.md", "# A\n")

    # Git's words depend on its version and language, but it names either the
    # folder that is missing or the file that points to it.
    with pytest.raises(
        Md2HtmlError, match=r"asking\): .*(?:/nonexistent/axlib-tests|/\.git)"
    ):
        build_site([tmp_path])
    assert names(tmp_path, include_ignored=True) == ["a.md"]


@needs_git
def test_ignore_file_that_git_cannot_read_is_an_error(tmp_path: Path) -> None:
    folder = make_repository(tmp_path / "notes", "private.md\n")
    write(folder / "private.md", "# Private\n")
    # Git does not follow a link here.  It warns, and answers without the rules.
    (folder / ".gitignore").rename(tmp_path / "shared-rules")
    (folder / ".gitignore").symlink_to(tmp_path / "shared-rules")

    with pytest.raises(Md2HtmlError, match=r"cannot tell .*\.gitignore"):
        build_site([folder])


@needs_git
def test_surrounding_git_hook_does_not_redirect_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = make_repository(tmp_path / "notes", "private.md\ntracked.md\n")
    write(folder / "private.md", "# Private\n")
    write(folder / "tracked.md", "# Tracked\n")
    write(folder / "a.md", "# A\n")
    git(folder, "add", "--force", "tracked.md")
    other = make_repository(tmp_path / "other", "")
    write(other / ".git" / "info" / "exclude", "a.md\n")

    monkeypatch.setenv("GIT_INDEX_FILE", str(other / ".git" / "index"))
    monkeypatch.setenv("GIT_COMMON_DIR", str(other / ".git"))
    assert names(folder) == ["a.md", "tracked.md"]
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(other))
    assert names(folder) == ["a.md", "tracked.md"]
    # Such as a hook of "git --literal-pathspecs commit".
    for kind in ("LITERAL", "GLOB", "NOGLOB", "ICASE"):
        monkeypatch.setenv(f"GIT_{kind}_PATHSPECS", "1")
    assert names(folder) == ["a.md", "tracked.md"]


@needs_git
def test_repository_configuration_runs_no_command(tmp_path: Path) -> None:
    folder = make_repository(tmp_path / "notes", "private.md\n")
    write(folder / "private.md", "# Private\n")
    write(folder / "a.md", "# A\n")
    git(folder, "add", ".gitignore")
    ran = tmp_path / "ran"

    git(folder, "config", "core.fsmonitor", f"touch '{ran}'; false")
    assert names(folder) == ["a.md"]
    assert not ran.exists()

    # In a partial clone git fetches a missing object, here the .gitignore of
    # a sparse checkout, over the SSH command that the repository names.
    git(folder, "config", "core.fsmonitor", "false")
    git(folder, "update-index", "--skip-worktree", ".gitignore")
    (folder / ".gitignore").unlink()
    shutil.rmtree(folder / ".git" / "objects")
    (folder / ".git" / "objects").mkdir()
    git(folder, "config", "core.repositoryFormatVersion", "1")
    git(folder, "config", "extensions.partialClone", "origin")
    git(folder, "config", "remote.origin.url", "ssh://git.example.net/notes")
    git(folder, "config", "core.sshCommand", f"touch '{ran}'; false")
    # Some versions of git warn that the object is missing, which is an error.
    with contextlib.suppress(Md2HtmlError):
        build_site([folder])
    assert not ran.exists()


@needs_git
def test_cli_reports_skipped_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(make_repository(tmp_path, "private/\n"))
    write(tmp_path / "a.md", "# A\n")
    write(tmp_path / "private" / "b.md", "# B\n")
    write(tmp_path / "private" / "c.md", "# C\n")

    assert main(["-r", ".", "--strict"]) == 0
    captured = capsys.readouterr()
    assert captured.out == "a.md -> a.html\n"
    assert captured.err == (
        "skipped 2 files that git ignores; --include-ignored converts them\n"
    )

    assert main(["-r", ".", "--json"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["skipped"] == ["private/b.md", "private/c.md"]
    assert captured.err == ""

    assert main(["-r", ".", "--include-ignored", "-q"]) == 0
    assert capsys.readouterr().err == ""
    assert (tmp_path / "private" / "b.html").is_file()

    assert main(["private"]) == 2
    assert capsys.readouterr().err == (
        "axlib md2html: no Markdown files found except 2 files that git ignores; "
        "--include-ignored converts them\n"
    )

    assert main(["-r", ".", "--index", "private/b.md"]) == 2
    assert capsys.readouterr().err == (
        "axlib md2html: private/b.md: git ignores the --index file; name it as a PATH "
        "too, or use --include-ignored\n"
    )
    assert main(["-r", ".", "private/b.md", "--index", "private/b.md", "-q"]) == 0
