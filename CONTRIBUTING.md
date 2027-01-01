# Contributing to lllarge

**English** · [Русский](CONTRIBUTING.ru.md)

We welcome issues and pull requests in English and Russian. Start with the [user guide](docs/guide/en.md). For a bug report, include the app and Windows versions, the steps to reproduce and what you expected. Report security issues [privately](SECURITY.md).

## Third-party projects

Before studying, comparing, citing or using an application or library, verify that its own GitHub repository has at least 1,000 stars. Skip projects whose count is lower or unverified. Direct dependencies and CI actions also follow the [maintenance requirements](AGENTS.md#dependencies-tests-and-documentation).

## Run the app locally

Install Python 3.12–3.15, [uv](https://docs.astral.sh/uv/) and Node.js for the JavaScript tests. Create a branch from `master` and use your GitHub noreply address for commits.

```powershell
uv sync --locked --group dev --group docs --group build
uv run --no-sync lllarge --mock
```

Demo mode simulates iCloud in memory. Use generated files and an empty destination. Keep real photos, credentials, session files, local paths and databases out of tests and commits.

## Find your way around

| Area | Where to start |
| --- | --- |
| Desktop app and translations | [Entry point](src/lllarge/cli.py) and [language files](src/lllarge/locales) |
| Local API and UI | [Routes](src/lllarge/web/routes) and [UI shell](src/lllarge/web/static/index.html). Add panels, styles and scripts to the shell in load order. |
| Transfers | [Scheduler](src/lllarge/engine/scheduler.py) and [individual attempts](src/lllarge/engine/attempt.py) |
| Cloud access | [Backend contract](src/lllarge/backends/base.py) and [offline backend](src/lllarge/backends/mock.py) |
| SQLite | [StateStore](src/lllarge/db/store.py) exposes the job, item and catalog operations. |

## Check a change

Add a deterministic test using a temporary folder and synthetic data. For UI changes, check both languages. Run the same checks as CI before opening a pull request.

```powershell
uv run --no-sync ruff format --check src tests scripts
uv run --no-sync ruff check src tests scripts
uv run --no-sync coverage run --source=lllarge -m pytest -v
uv run --no-sync coverage report -m
uv run --no-sync python scripts/coverage_badge.py
uv run --no-sync zensical build --strict
uv run --no-sync python scripts/check_dependencies.py --offline
```

Use `uv run --no-sync ruff format src tests scripts` to apply formatting. Include an updated `assets/coverage.svg` if the rounded result changes. CI checks the badge on Windows with Python 3.13.

## Documentation and builds

Keep [README.md](README.md) and [README.ru.md](README.ru.md) in sync. Preserve the language links and use matching UI labels. Update both guides and their shared section IDs. GitHub Pages builds the public pages from `docs/` on `master` with Jekyll. Zensical builds the full documentation for local review. Run `uv run --no-sync zensical serve` to preview it.

Build on Windows with `powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\build_windows.ps1`. The script checks the executable in demo mode. Leave build output out of the commit.

Use Conventional Commits. Target `master` and describe the problem, the result and your checks in the pull request. Changes follow the [project license](LICENSE). The detailed [project rules](AGENTS.md) and [release procedure](docs/releases.md) are in Russian.
