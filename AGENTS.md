# AGENTS.md

## Local Checks and Pre-Commit Hooks

This repository uses [Lefthook](https://github.com/evilmartians/lefthook) and [Ruff](https://docs.astral.sh/ruff/) for Python linting and formatting. Node.js is not required.

### Install Tools and Git Hooks

Install `lefthook` and `ruff` via `uv` (or `pipx`):

```bash
uv tool install lefthook
uv tool install ruff
lefthook install
```

### Run Pre-Commit Hooks

```bash
lefthook run pre-commit
```

### Lint and Format Commands (CI Parity)

Run these commands from the repository root before opening a pull request:

```bash
ruff check .
ruff format --check .
```

To auto-format Python files locally:

```bash
ruff format .
```
