# Development guide

## Teaching-oriented source rules

Every Python module has a module-level docstring with purpose, network context,
dependencies, and a usage example. Every function documents `Args`, `Returns`,
and `Raises`. Inline comments should explain why a Python technique or network
automation guardrail is used rather than narrating obvious syntax.

Run the audit directly:

```bash
uv run python tools/audit_docstrings.py src
```

The audit reads the source with `ast` and never imports it. It reports a
module without a docstring, a function whose docstring lacks an `Args`,
`Returns`, or `Raises` section, and a function defined twice in the same
module or class (the second silently replaces the first). It prints one line
per problem on standard error and exits with status 1 when it finds any.

`axlib.calc` (`add`, `subtract`, `multiply`, `divide`) is the smallest example
of these rules: typed functions, full docstrings, and a doctest, with no
network code. Start there when learning how the package is written.

## Quality workflow

```bash
make sync
make format
make check
make build
```

| Target | What it runs |
| --- | --- |
| `make sync` | `uv sync --all-groups`: the project, every optional extra, and the tools. |
| `make format` | `ruff format .`, then `ruff check --fix .`. Ruff also formats Python code blocks inside Markdown files. |
| `make lint` | `ruff format --check .`, `ruff check .`, and `ty check src/`. |
| `make docs-audit` | The docstring audit above. |
| `make test` | pytest with coverage. |
| `make check` | `lint`, `docs-audit`, and `test`: run it before every commit. |
| `make deps` | Raise every dependency to its newest version that passes `make check` on each supported Python, and hold back only what fails: the first step of a release (see [Dependencies](#dependencies)). |
| `make deps-check` | Fail when a dependency is behind its newest version without a hold: the release gate. |
| `make docs` | Build the documentation site in `site/` (see [Documentation site](#documentation-site)). |
| `make build` | `uv build`: the source tarball and the wheel in `dist/`. |
| `make install-test` | `make build`, then `install.sh` end to end in a container (see [Testing the installer](#testing-the-installer)). |
| `make clean` | Remove `.venv`, caches, `build/`, `dist/`, and `site/`. |
| `make help` | List the targets. |

The `dev` dependency group includes every optional extra of the project
(`axlib[collect,markdown,textfsm,tui]`), so a plain `uv sync` installs
Textual, TextFSM, markdown-it-py, and netmiko, `ty` can check
`axlib.credentials.tui`, `axlib.parse`, `axlib.md2html`, and
`axlib.collect`, and pytest exercises them. Add dependencies with `uv add`: `uv add --optional EXTRA ...` for a package only
one optional part needs (then add the extra to the `dev` group if it is new),
`uv add --dev ...` for tooling, never `pip install`.

## Source layout

| Module | Responsibility |
| --- | --- |
| `__init__.py`, `secrets.py`, `config.py` | The original `import axlib as ax` API (`ax.getkeys()` and friends), kept for existing scripts, and its settings snapshot. |
| `credentials/` | Settings, the lookup chain (`manager.py`, `providers.py`), the two encrypted stores, `StoreAdmin`, the CLIs, `netenv`, and the optional TUI. See [Credential administration layers](#credential-administration-layers). |
| `radius.py` | `axlib radius`, a standard-library RADIUS client. |
| `parse/` | `axlib parse`, in the order data flows: `capture.py` cuts captures into commands, `templates.py` finds each command's template, `snapshot.py` runs TextFSM, `normalize.py` makes records comparable, and `diff.py` compares snapshots. `settings.py` reads `[textfsm]`; `errors.py` holds the exceptions. |
| `collect/` | `axlib collect`: `device.py` logs in to one device through netmiko and runs the commands, and `runner.py` checks the request, guards against account lockout, runs the devices in parallel, and writes the files and the report. `errors.py` holds the exceptions. |
| `md2html/` | `axlib md2html`: `render.py` parses Markdown and gives headings anchors, `site.py` finds files and rewrites and checks links, `gitignore.py` asks git which files it ignores, `page.py` holds the HTML layout. |
| `tf/` | The text filters, one module per filter, sharing `_cli.py`. |
| `calc.py` | Teaching examples. |

A credential lookup flows from `secrets.getkeys()` through `config.py`
(settings loaded once) to `credentials.manager.lookup_values()`, which asks
the environment, then the Redis cache, then the SQLite store, then the text
store. The `tf`, `parse`, `collect`, and `md2html` packages load their
exported names lazily, from a table that `__getattr__` reads
(`_FILTER_EXPORTS` in `tf`, `_LAZY_EXPORTS` in the others); in `tf` and
`parse`, whose modules also run on their own, this keeps `python -m` on one
module from importing it twice.

## Test strategy

- Pure text transformations use focused input/output tests.
- CLI tests use temporary files so standard pipeline behavior is exercised
  without touching operator data.
- Credential precedence tests use fake cache and encrypted-store providers. Unit
  tests must not require a live Redis server or real credentials.
- SQLite tests use temporary databases and generated test keys to verify CRUD,
  wrong-key rejection, ciphertext tamper detection, file modes, and absence of
  plaintext credential values in the database bytes.
- Backwards-compatibility tests call `import axlib as ax; ax.getkeys()` and verify
  `$USER` selection plus configured shared-service fallback.
- Optional integration tests may use disposable Redis and temporary encrypted credential files in
  a protected CI environment.

## Adding a text filter

1. Implement a pure, typed transformation function.
2. Expose `transform_text` as an alias while keeping a descriptive public name.
3. Use helpers from `axlib.tf._cli` for `INPUT`, `--output`, and `--encoding`.
4. Add the command to `axlib.tf.__main__.COMMAND_MODULES` and `pyproject.toml`.
5. Document exactly which text can be changed or destroyed.
6. Add unit and CLI tests, including line endings and empty input.

## Adding a comparison profile to `axlib parse`

A profile in `axlib.parse.normalize.PROFILES` tells `axlib parse diff` which
fields identify a record, which hold interface names, and which change on
every run, for one spelled-out command. It is used only when the command's
template marks no `Key` fields, so prefer `Key` in a template you control.

1. Check the field names the ntc templates produce on each platform
   (`axlib parse templates -p PLATFORM COMMAND` shows the template file).
   axlib names the command after the template's file name, so list every
   spelling the platforms use.
2. Add the command to `PROFILES`, reusing a `Profile` when the fields match,
   or add each platform's spelling of a field to the existing one.
3. Add each template to the table in `tests/test_parse_profiles.py`, which
   checks the key and dropped fields against the installed templates. For a
   neighbor table, add a sample there too: the tests parse it twice, with the
   rows reordered and the timers moved, and expect no change, then with one
   neighbor gone, and expect it reported.
4. Update the profile table in `docs/PARSING.md`.

## Documentation site

Every Markdown guide is also published as HTML at
<https://robert-patrick-texas.github.io/axlib/>, built by the project's own
`axlib md2html` ([MARKDOWN.md](MARKDOWN.md)).

- `make docs` converts the files listed in `DOCS` in the `Makefile`, in
  sidebar order, into `site/`, with `README.md` as `index.html`, the GitHub
  and PyPI links in every page's top bar, and footers linking to each source
  file at `DOCS_REF` (default `main`). It uses `--strict`, so a broken link or
  `#section` fails the build. Open `site/index.html` to check it. `site/` is
  ignored by Git.
- `.github/workflows/docs.yml` runs `make docs DOCS_REF=<tag>`, then deploys
  `site/` to GitHub Pages. The release workflow calls it as its last job, so
  the site is built from each release's tag (see [Releasing](#releasing)). Run
  it from the Actions tab ("Run workflow") to publish again without a
  release.
- The repository's Pages source is "GitHub Actions". The `github-pages`
  environment allows deployments from the `main` branch and from `v*` tags,
  which is what lets a release's workflow, running on its tag, deploy.
- `test_project_documentation_has_no_broken_links` in `tests/test_md2html.py`
  checks the same links in every `make check`, so a broken link is found
  before release.

When adding a guide, add it to `DOCS` in the `Makefile`, link it from the
README's Documentation list, and check that `MANIFEST.in` ships it.

## Continuous integration

`.github/workflows/ci.yml` runs on every push to `main` and every pull
request:

| Job | What it checks |
| --- | --- |
| `make check (Python ...)` | `make check` on Python 3.11, 3.12, 3.13, 3.14, and 3.15. `UV_LOCKED=1` makes an out-of-date `uv.lock` an error instead of an update. |
| `docs` | `make docs`, which fails on a broken link. |
| `build` | `uv build` and `twine check --strict`, the metadata check PyPI applies. The tarball and wheel are kept for the jobs after it. |
| `install.sh (fresh)` | `tools/installer-test.sh` on that tarball: a new host with every optional part. |
| `install.sh (upgrade)` | The same, upgrading from the previous release, rolling back to it, and upgrading again. |

Commits go straight to `main`, so CI reports on a commit after it is pushed
rather than stopping it: follow a run with `gh run watch`, or on the Actions
tab. Run `make check` before every commit as before, and `make install-test`
after changing `install.sh`. The release workflow runs the same checks on the
release tag and publishes nothing unless they all pass.

Every action in `.github/workflows/` is pinned to a full commit hash, with
its version in a comment, so a moved tag cannot change what runs.
`.github/dependabot.yml` has Dependabot propose updates once a week, as one
pull request that changes the hashes and the comments together, and only for
versions released at least a week earlier. CI runs on the pull request.

## Dependencies

Every release references, and is tested with, the newest version of each
direct dependency: the runtime dependencies, the optional extras, and the
`dev` group in `pyproject.toml`, even a version published the same day. A
dependency stays on an older version only when its newest version fails
`make check`. That is a *hold*, and it lasts one release.

```bash
make deps          # tools/dependencies.py upgrade: the first step of a release
make deps-check    # tools/dependencies.py check: the release gate
```

`make deps`:

1. Has uv resolve a copy of `pyproject.toml` without the holds' upper bounds,
   which gives the newest version of each dependency that every supported
   Python can use.
2. Raises every requirement to that version: a `>=` lower bound, or `==` for
   ruff, which is pinned exactly so that new lint rules arrive only through
   this step. Then `uv lock --upgrade` updates every package in `uv.lock`,
   and `make check` runs on each Python version in the classifiers, each in
   its own environment under `build/dependencies/`, where the logs are kept.
   It stops with an error if the tests ran on another Python, as they do when
   the repository has moved and an environment still names the old folder.
   Delete the environment it names and run `make deps` again.
3. If that fails, puts the files back and tries one dependency at a time. A
   dependency whose newest version fails is held at the version that passed,
   below the failing one (`textual>=8.2.8,<9.1.0`, or `ruff==0.16.7`), and
   recorded in `tools/dependency-holds.toml` with the date and the first
   failure. Then it upgrades the other packages in `uv.lock`, the ones only
   other packages need, if `make check` still passes; otherwise they keep
   their versions and the notes say why. A failing run is repeated once and
   counts only if it fails again, so a test that fails now and then does not
   hold back a dependency.
4. Prints a `### Dependencies` section for the release notes: what was
   upgraded, and each hold with what failed. Its progress goes to standard
   error.

A hold is a temporary exception. The next `make deps` removes every hold's
upper bound and tries the newest version again, and the hold disappears once
it passes. A hold is often a small change the new version asks for, such as a
new lint rule or a deprecation; make the change and run `make deps` again
rather than releasing with the hold.

`make deps-check` resolves the newest versions again and fails when a
dependency has a newer version than `pyproject.toml` asks for and no hold for
exactly that version, when a requirement has an upper bound that no hold
explains, or when a held dependency is not named in the version's
`RELEASE_NOTES.md` section. The release workflow runs it before anything is
published, so a dependency released after `make deps` ran also stops the
release. Run `make deps` again, commit, and move the tag.

Do not add upper bounds by hand. `make check` compares `pyproject.toml` with
the holds file without the network
(`test_this_projects_holds_match_its_pyproject`), so a hand-made bound fails
the next push. `setuptools` in `[build-system]` is left alone: every build
installs the newest setuptools in an isolated environment anyway.

## Releasing

The release number is written in exactly one place, `version` in
`pyproject.toml`. `axlib.__version__` reads it from the installed package
metadata, and `test_release_number_is_not_hard_coded_elsewhere` fails if the
number (or text such as "axlib" followed by a version) appears in any file
other than `pyproject.toml`, `uv.lock`, `CHANGELOG.md`, and `RELEASE_NOTES.md`
(the generated `site/` is skipped). Describe current behavior without a
version number so documents never go stale.

```bash
make deps                    # newest dependencies, tested; prints their notes
uv version --bump patch      # or minor / major; updates pyproject.toml and uv.lock
# Rename "## Unreleased" in CHANGELOG.md to "## <version> - <date>", and add a
# "## <version>" section to RELEASE_NOTES.md, with the Dependencies section
# that make deps printed.
make check                   # fails until both exist (tests/test_release_notes.py)
make docs                    # the site builds with no broken links
uv build                     # dist/axlib-<version>.tar.gz and the wheel
```

`MANIFEST.in` decides what goes into the source tarball, which is also what
`install.sh` installs from on a shared host. Its patterns name file types per
folder, so a new top-level file, example folder, or kind of example file is
left out until it is added there (a new guide in `docs/` is included); check
with `tar tzf dist/axlib-<version>.tar.gz`.

Then commit, tag the release commit with an annotated tag, and push both:

```bash
V=$(uv version --short)
git tag -a "v$V" -m "axlib $V"
git push origin main "v$V"
gh run watch                 # choose the Release run
```

Pushing the tag starts `.github/workflows/release.yml`, which publishes the
release. Each job runs only after the ones before it pass:

1. `ci`: every check in [Continuous integration](#continuous-integration), on
   the tagged commit. Its `build` job makes the only tarball and wheel; the
   jobs below publish those files.
2. `verify`: the tag is `v` followed by the version in `pyproject.toml`, its
   commit is on `main`, and `tools/dependencies.py check` passes (see
   [Dependencies](#dependencies)).
3. `GitHub release`: the release, with both files, and the version's section
   of `RELEASE_NOTES.md` as its notes (`tools/release_notes.py` drops the
   `## <version>` heading and raises the others one level).
4. `PyPI`: the same two files on PyPI.
5. `docs`: the documentation site, built from the tag.

PyPI accepts the upload by **trusted publishing**: the axlib project on PyPI
trusts `release.yml` in this repository when it runs in the `pypi`
environment, and the workflow proves its identity with a short-lived OpenID
Connect token from GitHub. No PyPI token is stored anywhere, so a
release can only be published by this workflow. The setup, made once:

- On PyPI, the project's Publishing settings list a GitHub publisher: owner
  `robert-patrick-texas`, repository `axlib`, workflow `release.yml`,
  environment `pypi`.
- On GitHub, the `pypi` environment allows deployments only from `v*` tags.

If a job fails for a reason outside the code, such as a network error, fix the
cause and choose "Re-run failed jobs" on the run; the jobs that passed are
kept. If the code must change and nothing has been published yet (the GitHub
release job has not run), delete the tag (`git push origin ":v$V"` and
`git tag -d "v$V"`), commit the fix, and tag again. PyPI never accepts a file
name twice, so once a release is on PyPI, a mistake needs a new version.

## Testing the installer

`tests/test_install_scripts.py` checks `install.sh`, `axuv`, and
`tools/installer-test.sh` with `bash -n` and `shellcheck` (skipped when
shellcheck is not installed), and checks that `axuv` refuses to run as an
ordinary user. The installer itself needs root and changes `/opt`, `/etc`,
and `/var/lib`, so `tools/installer-test.sh` runs it end to end in a
disposable `ubuntu:26.04` container with Docker instead:

```bash
make install-test                                          # a fresh install
make install-test FROM=path/to/axlib-<old-version>.tar.gz  # an upgrade
```

The script mounts itself, the tarballs, and the host's `uv` binary read-only
and runs again inside the container, as root. A fresh install uses
`--with-all`, then checks that `axlib version` prints the release, `current`
points at it, `axlib credentials network` can read its configuration,
`WITH_ALL` and each optional part are recorded in `/etc/axlib/install.env`,
and each part is importable. `install.sh update --dry-run`, as root and as a
member of `netops`, must find it up to date. A second run with `--no-textfsm`
and `--no-collect` must record `WITH_ALL='0'`, uninstall ntc-templates and
netmiko, and keep the other parts. It turns both off because netmiko needs
TextFSM and ntc-templates: they stay as long as `axlib collect` is installed.
With `FROM`, it installs the old release with the credential manager only,
upgrades and adds parsing, Markdown, and collecting (checking that the
recorded option kept the credential manager), rolls back as
[INSTALL.md](INSTALL.md#rolling-back-axlib) describes, and upgrades again
with the new release's `install.sh update`. A static web server on
`127.0.0.1`, named by `UPDATE_URL`, stands in for GitHub's API and offers the
new tarball. The update must refuse it while the published digest is wrong,
exit with status 100 from `--dry-run`, refuse the stand-in's self-signed
HTTPS certificate unless given `-k` (with a warning) or
`-- --cacert FILE`, and refuse a mistyped option. Then it must install the
release through tinyproxy with `--proxy`: the proxy's log has to show the
release, the tarball, and uv's `CONNECT pypi.org:443` (the uv cache is
emptied first, so uv must download), and the update must keep `axlib.toml`,
the key, and a credential record. A run downloads Python and packages and
takes about two minutes. `INSTALL_TEST_IMAGE` selects another image, and CI runs
both tests on every push, upgrading from the previous release.

## Credential administration layers

Administration code is layered so that every rule lives in exactly one place:

| Module | Responsibility |
| --- | --- |
| `credentials/profiles.py` | Which fields each record type allows and requires. |
| `credentials/admin.py` | `StoreAdmin`: the Python API. Name normalization, profile validation, Redis invalidation, status, and advice notes. |
| `credentials/store_cli.py` | The one CLI implementation, parameterized by `StoreKind`. |
| `credentials/sqlite_cli.py`, `file_cli.py` | Thin wrappers that pick a store. |
| `credentials/tui/` | The optional Textual app: `app.py` (main screen), `screens.py` (dialogs), `widgets.py`, `theme.py`, and a launcher in `__init__.py`. |

Front ends collect input and display results; they call `StoreAdmin` rather
than the raw store classes. Every command module runs on its own with
`python -m`, as listed in the README's Commands table, and so do the modules
that are useful by themselves (`credentials.profiles` and
`credentials.admin`).

## Testing the TUI

TUI tests use Textual's headless `App.run_test()`, which returns a `Pilot`
that presses keys and clicks buttons. Each test drives the app the way an
operator would and then checks the store through `StoreAdmin`. Tests call
`asyncio.run()` themselves, so no pytest plugin is needed, and they skip
automatically when the `tui` extra is not installed.

Keep these TUI-specific rules when changing the app:

- Never pass a secret to `notify()`, `log()`, or an exception message.
- Give background workers an explicit `description`; Textual otherwise builds
  one from the worker's arguments, which could include secrets.
- Do not let exceptions escape code that holds secrets: Textual's crash report
  prints local variables.
- Keep `RecordChange.values` declared with `repr=False`.

## Adding a credential backend

Implement the small structural interfaces in `axlib.credentials.manager` and
inject the provider into `lookup_values()` in tests. A production backend must:

- Never log secret values.
- Have explicit timeouts for remote calls.
- Use context management or an equivalent unconditional cleanup path.
- Treat encryption/TLS verification failures as errors, not silent fallbacks.
- Preserve caller-over-backend precedence.
