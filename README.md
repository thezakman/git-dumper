# git-dumper

A tool to dump a git repository from a website.

## Install

Python 3.9 or newer is required. For an isolated command-line installation,
install this fork directly from GitHub with `pipx`:

```bash
pipx install git+https://github.com/thezakman/git-dumper.git
```

The equivalent commands for `pip` and [`uv`](https://docs.astral.sh/uv/) are:

```bash
python -m pip install git+https://github.com/thezakman/git-dumper.git
uv tool install git+https://github.com/thezakman/git-dumper.git
```

From a local checkout:

```bash
pipx install .
# or
python -m pip install .
# or
uv tool install .
```

> [!NOTE]
> The `git-dumper` name on PyPI belongs to the upstream project. Until this
> fork has a distinct PyPI distribution name or upstream publishing access,
> `pip install git-dumper` installs the upstream release. Use the GitHub URL
> above to install this fork.

## Usage

```text
git-dumper [OPTIONS] URL DIR
```

Run `git-dumper --help` for the complete, colorized option reference and
`git-dumper --version` to show the installed release.

### Example

```
git-dumper http://website.com/.git ~/website
```

### Custom arguments

Some targets don't serve the raw `.git` files in the usual way. The following
arguments help with those cases.

#### HTTP Method

Some targets only serve the raw `.git` files over a non-`GET` method. Use
`-X`/`--method` to change the HTTP method used for every request:

```
git-dumper -X POST http://website.com/.git ~/website
```

#### Ignore HTTP status

Some targets respond with a non-200 status (e.g. `500`) while still returning
the real content. Use `--any-status` to accept any status code as long as the
body is non-empty and not HTML:

```
git-dumper --any-status http://website.com/.git ~/website
```

#### Invalid TLS certificates

TLS certificate verification is enabled by default. For an authorized target
with an expired or self-signed certificate, use `-k`/`--insecure` to continue:

```
git-dumper -k https://website.com/.git ~/website
```

This option disables certificate verification for every request in that run.
For a private certificate authority, prefer setting `REQUESTS_CA_BUNDLE` to its
PEM bundle instead.

#### Console output

Colors are enabled automatically in interactive terminals and disabled when
output is redirected. Set `NO_COLOR=1` or pass `--no-color` to disable colors.
The default output uses a live progress bar and summarizes each download stage.
The label follows the path most recently started by the worker pool while the
counter tracks completed paths. Use `--verbose` to replace the progress bar
with each HTTP response and skipped file, including expected `404` responses.


### Disclaimer

**Use this software at your own risk!**

You should know that if the repository you are downloading is controlled by an attacker,
this could lead to remote code execution on your machine.

## Build and validate

Install the development tools, then build both supported distribution formats:

```bash
python -m pip install -e ".[dev]"
python -m build
python -m twine check dist/*
```

Install the generated wheel exactly as an end user would:

```bash
python -m pip install --force-reinstall dist/git_dumper-1.2.0-py3-none-any.whl
git-dumper --version
```

The Docker image uses the same package metadata and console entry point:

```bash
docker compose build
docker compose run --rm git-dumper --help
```

## How does it work?

The tool will first check if directory listing is available. If it is, then it will just recursively download the .git directory (what you would do with `wget`).

If directory listing is not available, it will use several methods to find as many files as possible. Step by step, git-dumper will:
* Fetch all common files (`.gitignore`, `.git/HEAD`, `.git/index`, etc.);
* Find as many refs as possible (such as `refs/heads/master`, `refs/remotes/origin/HEAD`, etc.) by analyzing `.git/HEAD`, `.git/logs/HEAD`, `.git/config`, `.git/packed-refs` and so on;
* Find as many objects (sha1) as possible by analyzing `.git/packed-refs`, `.git/index`, `.git/refs/*` and `.git/logs/*`;
* Fetch all objects recursively, analyzing each commits to find their parents;
* Run `git checkout .` to recover the current working tree
