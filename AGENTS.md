# AGENTS.md — Contributor guide for `lllarge`

All contributors and AI agents working on `lllarge` must follow these rules for development, testing, documentation, and releases.

---

## 1. Git and branching

- **Use `master` as the default branch.** Never use `main`.
- Use `master` in CI workflows, releases, and documentation links.
- Follow Conventional Commits (`feat:`, `fix:`, `docs:`, `test:`, `refactor:`, `chore:`, `build:`).
- Use your GitHub `noreply` email address for Git history.

**Never commit any of the following**

- Secrets, Apple ID passwords, session cookies, or tokens (`sessions/`, `cookies/`, `.env`)
- Local databases or logs (`*.sqlite`, `*.db`, `*.log`)
- Build artifacts or local environments (`.venv/`, `dist/`, `build/`, `*.spec`, `site/`)
- Personal file paths, account identifiers, or examples from private archives

---

## 2. Project layout

```text
src/lllarge/
├── cli.py                 # lllarge entry point and application window startup
├── config.py              # AppPaths, UserSettings, and rotating logs
├── models.py              # Pydantic models (JobRecord, ItemRecord, RemoteAsset, DryRunSummary)
├── errors.py              # Error categories and localized user-facing messages
├── platform/              # Windows/macOS adapters for long paths, NFC, and sleep prevention
├── db/store.py            # SQLite StateStore in WAL mode (jobs, items, attempts, remote_index, hash cache)
├── scanner/               # Streaming SHA-256, EXIF, QuickTime, Live Photos, and three-level deduplication
├── backends/              # CloudBackend interface, ICloudPhotosBackend, and MockFaultInjectionBackend
├── engine/                # TransferEngine (backoff, Retry-After, PAUSED_AUTH, HTTP Range) and EventBus
└── web/                   # FastAPI on 127.0.0.1 with a session token and UI assets under static/

tests/                     # pytest unit, integration, and fault injection tests
docs/                      # Zensical docs configured in mkdocs.yml (ADRs, architecture, requirements, UI prototype)
scripts/build_windows.ps1  # Reproducible standalone Windows executable build with PyInstaller
.github/workflows/         # CI (tests, linting, Zensical) and Windows releases
```

---

## 3. Engineering requirements

Every change must preserve these guarantees.

1. **Keep source folders read-only.** When uploading to iCloud, open source files only for reading. Never modify, move, or delete them.
2. **Follow the Remote Drive model.** Uploads must use no extra disk space for media.
   - Stream files in fixed-size chunks using `O(1)` memory.
   - Never copy photos or videos to `%TEMP%` or a staging directory.
   - Never cache thumbnails on disk.
   - Keep `state.sqlite` and rotating logs in the application's own data directory.
3. **Make downloads atomic.** Write to `<target>.lllarge.part` in the destination directory. Support resuming with `HTTP Range`. Verify the file size before renaming it with `os.replace`, then set `mtime` to the capture time.
4. **Protect the local server and credentials.** Bind the server only to `127.0.0.1` and protect it with a unique token for each session (`X-LLLarge-Token`). **Never** write the Apple ID password to disk or include it in logs.
5. **Isolate the transport layer.** Route all cloud operations through the `CloudBackend` interface. Keep `TransferEngine`, `StateStore`, and the UI independent of `icloudpd` internals and iCloud web protocols.
6. **Preserve progress when failures occur.** On network errors or HTTP `421`/`429` responses, move the item to `retry_wait`, apply backoff, and honor `Retry-After`. If the session expires, switch to `paused_auth` without losing progress. Mark corrupt files as `failed` and continue processing the rest of the queue.

---

## 4. Development workflow and required checks

Use `uv` exclusively to manage the Python 3.12+ environment.

```powershell
# Install all dependency groups
uv sync --locked --group dev --group docs --group build

# Launch the application with iCloud
uv run lllarge

# Launch the application with the local mock backend
uv run lllarge --mock
```

**Run all checks before every commit and before pushing to `master`.** These checks cover linting, tests with coverage, a strict documentation build, and dependency verification.

```powershell
uv run --no-sync ruff check src tests scripts
uv run --no-sync coverage run --source=lllarge -m pytest -v
uv run --no-sync coverage report -m
uv run --no-sync zensical build --strict
uv run --no-sync python scripts/check_dependencies.py --offline
```

### Dependencies, tests, and documentation

- **Check GitHub stars before considering a third-party project.** Require at least 1,000 stars on the exact upstream repository before studying an application, comparing it with lllarge, citing its measurements, using it as a design reference, or adopting its code, tools, or libraries. Check `stargazers_count` first. Skip candidates below the threshold or without a verified count. A fork must qualify on its own.
- Each direct dependency and each GitHub Action used in CI must have at least 1,000 GitHub stars, a repository open for development, and either a commit on its default branch or a release within the last 30 days. When packages change, update the [dependency audit](docs/research/dependencies.md), including transitive dependencies. CI checks GitHub metrics on `master`.
- Add deterministic tests in `tests/` for every feature and bug fix. Use only synthetic data in `tmp_path`, `MockFaultInjectionBackend`, and fake iCloud clients. Never test with personal photos or videos, a live database, real tokens, or an active iCloud session.
- Update the relevant sections of `docs/` whenever you change the SQLite schema, REST or SSE APIs, UI behavior, or architecture. Record each major decision in a new architecture decision record (ADR) under `docs/adr/`.

---

## 5. Building and verifying the Windows executable

Run the build locally to produce a single standalone executable (`dist/lllarge-v<VERSION>-windows-x64.exe`) and its checksum file (`dist/SHA256SUMS.txt`).

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\build_windows.ps1
```

### PyInstaller and smoke tests

- Resolve UI assets, including `src/lllarge/web/static/index.html`, relative to `sys._MEIPASS` when running the packaged application. See `_resolve_static_dir()` in `src/lllarge/web/templates.py`.
- If a new dependency includes data files, explicitly bundle them with `--collect-data` or `--collect-all` in `scripts/build_windows.ps1`. Examples include `fido2/public_suffix_list.dat` and data bundled with `certifi`, `tzdata`, and `keyring`.
- **Never skip the smoke test.** The build script calls `scripts/smoke_windows.ps1` to verify the SHA-256 checksum and launch the executable with `--mock --no-browser --port 18765 --data-dir <temp_dir>`. The test checks for `200 OK` responses from `/`, `/api/health`, and `/api/auth/status`, verifies the application version and database isolation, then stops the test process.

---

## 6. Release policy and procedure

See the [release guide](docs/releases.md) for the full procedure and recovery steps.

### When to release

- Ship updates when they are ready. If a defect risks file loss, prevents startup, or blocks transfers, release a fix as soon as it passes the required checks.
- Group compatible fixes into a patch release. Use a minor release for new features. Documentation, tests, and internal changes alone do not require a release if users see no change in behavior.
- When asked to publish a release, follow the process through publication on GitHub and verify the published files. A commit or push to `master` alone does not trigger a release.

### How to release

1. **Choose the version.** Before 1.0, use `0.Y.Z`. Increment `Z` for fixes. For new features or breaking changes, increment `Y` and reset `Z` to zero. Document migration steps for every breaking change. From 1.0 onward, apply Semantic Versioning (SemVer) to public contracts.
2. **Update the version and changelog.** Keep `pyproject.toml`, `src/lllarge/__init__.py`, and `uv.lock` in sync. Document user-visible changes and limitations in `CHANGELOG.md` under `## [X.Y.Z] - YYYY-MM-DD`.
3. **Verify the commit.** Run the checks in sections 4 and 5 and review the contents of the commit. Push `master` and wait for CI to pass on that exact commit SHA.
4. **Tag the verified commit.** Create an annotated `vX.Y.Z` tag on the same commit and push only that tag.
5. **Verify the published release.** Wait for the `Release Windows Executable` workflow to finish. Verify the tag, `releases/latest`, both release assets, and the SHA-256 checksum of the published executable. Send the release link and verification results to the repository owner.

If a step fails, follow the recovery procedure in the release guide. **Never move a published tag or replace a published release asset.**
