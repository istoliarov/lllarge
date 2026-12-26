# AGENTS.md — Правила работы с репозиторием `lllarge`

Этот файл задаёт обязательные правила разработки, тестирования, документации и выпуска релизов для всех участников и AI-агентов, работающих с репозиторием `lllarge`.

---

## 1. Git и ветвление

- **Ветка по умолчанию — `master`** (никогда не использовать `main`).
- Все CI-воркфлоу, релизы и ссылки в документации должны быть выровнены на `master`.
- Коммиты оформлять в стиле Conventional Commits (`feat:`, `fix:`, `docs:`, `test:`, `refactor:`, `chore:`, `build:`).
- **Никогда не коммитить:**
  - секреты, пароли Apple ID, cookies/токены сессий (`sessions/`, `cookies/`, `.env`);
  - локальные базы данных и логи (`*.sqlite`, `*.db`, `*.log`);
  - артефакты сборок и окружение (`.venv/`, `dist/`, `build/`, `*.spec`, `site/`).

---

## 2. Структура проекта

```text
src/lllarge/
├── cli.py                 # Точка входа `lllarge` и запуск окна приложения
├── config.py              # AppPaths, UserSettings, ротируемые логи
├── models.py              # Pydantic-модели (Job, Item, RemoteAsset, DryRunSummary)
├── errors.py              # Таксономия ошибок + человеческие формулировки (RU)
├── platform/              # Windows/macOS адаптеры (длинные пути, NFC, anti-sleep)
├── db/store.py            # SQLite WAL StateStore (jobs, items, attempts, remote_index, hash cache)
├── scanner/               # Потоковый SHA-256, EXIF/QuickTime/Live Photos, 3-уровневая дедупликация
├── backends/              # Контракт CloudBackend, ICloudPhotosBackend, MockFaultInjectionBackend
├── engine/                # TransferEngine (backoff, Retry-After, PAUSED_AUTH, Range resume) и EventBus
└── web/                   # FastAPI (127.0.0.1 + токен сессии) + статический UI (static/index.html)

tests/                     # Автотесты pytest (unit + integration + fault-injection)
docs/                      # Документация MkDocs Material (ADR, архитектура, требования, прототип UI)
scripts/build_windows.ps1  # Воспроизводимая сборка standalone Windows .exe (PyInstaller)
.github/workflows/         # CI (тесты/линтер/MkDocs) и Release Windows .exe
```

---

## 3. Неприкосновенные инженерные инварианты

Нельзя нарушать при любых изменениях:

1. **Строго Read-Only для исходных папок пользователя:** при загрузке в iCloud файлы открываются только на чтение; исходники никогда не изменяются, не перемещаются и не удаляются.
2. **Модель «Remote Drive» (0 лишнего места на диске при загрузке):**
   - потоковое чтение чанками фиксированного размера (`O(1)` RAM);
   - никаких копий видео/фото в `%TEMP%` или staging-папки;
   - никакого дискового кэша миниатюр;
   - служебные файлы (`state.sqlite`, ротируемые логи) хранятся отдельно в каталоге данных приложения.
3. **Атомарность скачивания:** загрузка идёт в `<target>.lllarge.part` прямо в целевой папке с поддержкой докачки (`HTTP Range`), переименование через `os.replace` только после проверки размера, затем восстановление `mtime` по дате съёмки.
4. **Безопасность:** локальный сервер слушает только `127.0.0.1` и защищён одноразовым токеном (`X-LLLarge-Token`). Пароль Apple ID **никогда** не сохраняется на диск и не попадает в логи.
5. **Изоляция транспорта:** `TransferEngine`, `StateStore` и UI не должны зависеть от деталей `pyicloud` — всё взаимодействие идёт через контракт `CloudBackend`.
6. **Отказоустойчивость:** сетевые ошибки и `421`/`429` уходят в `retry_wait` с backoff + `Retry-After`, истечение сессии — в `paused_auth` (без потери прогресса), битые файлы — в карантин (`failed`) без остановки остальной очереди.

---

## 4. Ежедневный цикл разработки и обязательные проверки

Управление окружением — строго через `uv` (Python 3.12+):

```powershell
# Установка всех групп зависимостей
uv sync --group dev --group docs --group build

# Запуск приложения (реальный iCloud / локальный mock-режим)
uv run lllarge
uv run lllarge --mock
```

**Перед каждым коммитом и пушем в `master` обязательно прогнать все три проверки:**

```powershell
uv run ruff check src tests
uv run pytest -v --cov=lllarge --cov-report=term-missing
uv run mkdocs build --strict
```

### Требования к тестам и документации
- Любая новая фича или багфикс должны сопровождаться детерминированными автотестами в `tests/` (на `tmp_path` и `MockFaultInjectionBackend` / фейковых объектах `pyicloud`, без зависимости от реального Apple ID и сети).
- При изменении схемы SQLite, REST/SSE API, поведения UI или архитектурных решений обязательно обновлять соответствующие разделы в `docs/` и фиксировать крупные решения новым ADR в `docs/adr/`.

---

## 5. Сборка и проверка Windows `.exe`

Локальная сборка одного автономного файла (`dist/lllarge-v<VERSION>-windows-x64.exe` и `dist/SHA256SUMS.txt`):

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\build_windows.ps1 -Version 0.1.0
```

### Особенности PyInstaller, о которых нужно помнить
- Статика UI (`src/lllarge/web/static/index.html`) должна загружаться с учётом `sys._MEIPASS` (см. `_resolve_static_dir()` в `src/lllarge/web/app.py`).
- Если добавляются новые зависимости с data-файлами (как `fido2/public_suffix_list.dat`, `certifi`, `tzdata`, `keyring`), их нужно явно включить флагами `--collect-data` / `--collect-all` в `scripts/build_windows.ps1`.
- **Обязательный смоук-тест после сборки `.exe`:** запустить собранный бинарник с `--no-browser --port 18765 --data-dir <temp_dir>` и проверить ответы `200 OK` от `/`, `/api/health` и `/api/auth/status`, после чего остановить процесс.

---

## 6. Как выпускать релиз (Release Runbook)

1. **Поднять версию (SemVer `X.Y.Z`):**
   - `version` в `pyproject.toml`;
   - `__version__` в `src/lllarge/__init__.py`;
   - при необходимости обновить примеры версий в `README.md` и `docs/`.
2. **Прогнать полный контроль качества:**
   ```powershell
   uv run ruff check src tests
   uv run pytest -v --cov=lllarge
   uv run mkdocs build --strict
   ```
3. **Зафиксировать релизный коммит в `master`:**
   ```powershell
   git add pyproject.toml src/lllarge/__init__.py README.md
   git commit -m "chore(release): prepare vX.Y.Z"
   git push origin master
   ```
4. **Выпустить релиз на GitHub (два способа):**
   - **Способ A — через GitHub Actions (рекомендуемый):** создать и запушить тег `vX.Y.Z`:
     ```powershell
     git tag -a vX.Y.Z -m "Release vX.Y.Z"
     git push origin vX.Y.Z
     ```
     Воркфлоу `.github/workflows/release-windows.yml` автоматически прогонит `pytest`, соберёт `lllarge-vX.Y.Z-windows-x64.exe` + `SHA256SUMS.txt` на `windows-latest` и опубликует GitHub Release.
   - **Способ B — локальная сборка и публикация:** собрать бинарник через `./scripts/build_windows.ps1 -Version X.Y.Z`, прогнать смоук-тест `.exe`, создать релиз `vX.Y.Z` на `master` и прикрепить оба файла из `dist/` (`lllarge-vX.Y.Z-windows-x64.exe` и `SHA256SUMS.txt`).
5. **После публикации проверить:**
   - в релизе на GitHub доступны и `.exe`, и `SHA256SUMS.txt`;
   - описание релиза содержит список изменений, инструкцию запуска и контрольную сумму SHA-256;
   - CI на `master` зелёный.
