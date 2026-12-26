<p align="left">
  <img src="assets/lllarge-icon.png" alt="lllarge icon" width="72" align="left" style="margin-right: 16px;">
</p>

# lllarge

<p align="left">
  <img alt="Python 3.12+" src="https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white">
  <img alt="Windows x64" src="https://img.shields.io/badge/Windows-x64%20Standalone%20EXE-0078D6?logo=windows&logoColor=white">
  <img alt="macOS Planned" src="https://img.shields.io/badge/macOS-Ready%20Core-000000?logo=apple&logoColor=white">
  <img alt="License MIT" src="https://img.shields.io/badge/License-MIT-green">
</p>

**lllarge** — кроссплатформенная утилита с графическим UI для безопасной, последовательной и отказоустойчивой массовой и поштучной загрузки и скачивания больших фото- и видеоархивов (15 000+ файлов, видео >2 ГБ, Live Photos) в **iCloud Photos** и обратно.

---

## Зачем это нужно

Официальные инструменты Apple неудобны для больших локальных архивов с iPhone:
- **iCloud для Windows** требует полную синхронизацию и свободное место на системном диске под весь объём медиатеки.
- **Браузер `icloud.com`** не умеет загружать папки целиком, ограничивает партии (~1000 файлов) и падает на крупных видео и обрывах сети.

**lllarge** работает как потоковый мост (**Remote Drive**):
- **0 байт лишнего места на диске при загрузке** — исходные папки открываются строго *read-only*, байты передаются напрямую с диска чанками, без копирования в `%TEMP%` и без дискового кэша миниатюр.
- **Трёхуровневая дедупликация** — убирает внутренние дубликаты между смарт-папками (`Camera Roll` / `Videos` / `Live Photos`), помнит загруженное в локальной `state.sqlite` (`WAL`) и сверяется с существующей медиатекой iCloud.
- **Сохранение оригиналов и метаинформации** — оригинальные байты без перекодирования, `EXIF` / `QuickTime` даты, пары **Live Photos** (`HEIC` + `MOV`, `content.identifier`).
- **Авто-восстановление при сбоях** — exponential backoff + jitter, соблюдение `Retry-After` (`HTTP 421/429`), пауза с сохранением прогресса при истечении 2FA (`PAUSED_AUTH`), атомарное скачивание `*.lllarge.part` с докачкой по HTTP `Range`, карантин битых файлов.
- **Anti-Sleep** — не даёт Windows/macOS уйти в сон во время многочасовой передачи.

---

## Быстрый старт (Windows — один `.exe`, без консоли, ничего устанавливать не нужно)

1. Скачайте готовый файл **`lllarge-v0.3.1-windows-x64.exe`** на странице [**Releases**](../../releases).
2. Запустите его двойным кликом — откроется **единое нативное окно приложения** (WebView2, без чёрной консоли) в стиле **Google Material Design 3** с поддержкой Светлой/Тёмной/Авто темы, 4K HiDPI и **автообновления из GitHub Releases** (по GitHub PAT из Windows Credential Manager). Закрытие окна автоматически завершает фоновый сервер.
3. Войдите в Apple ID (+ код 2FA), выберите папку или файлы, выполните **Dry Run** (проверка дубликатов и квоты iCloud) и запустите передачу.

> Пароль Apple ID **никогда не сохраняется на диске** и не попадает в логи. Локальная база состояния (`state.sqlite`, ~5–15 МБ) и логи хранятся в `%LOCALAPPDATA%\lllarge`.

Полезные флаги CLI для `.exe`:
```powershell
.\lllarge-v0.3.1-windows-x64.exe --mock       # Демо-режим без реального Apple ID
.\lllarge-v0.3.1-windows-x64.exe --browser    # Открыть в системном браузере вместо окна
.\lllarge-v0.3.1-windows-x64.exe --no-browser # Запустить только локальный сервер
.\lllarge-v0.3.1-windows-x64.exe --port 8765  # Задать фиксированный порт
```

---

## Архитектура

```mermaid
flowchart LR
    UI["Desktop Web UI (127.0.0.1)"] <--> API["FastAPI + SSE"]
    API --> ENG["Transfer Engine (Backoff, Anti-Sleep, Range)"]
    ENG --> DB[("SQLite WAL (jobs, items, remote_index)")]
    ENG --> SCAN["Read-Only Scanner + 3-Level Dedup"]
    ENG --> BE["CloudBackend (iCloudPhotos / Mock)"]
```

Подробная документация (ADR, схема SQLite, контракт `CloudBackend`, спецификация UI, план PoC и анализ реального архива) находится в каталоге [`docs/`](docs/index.md).

---

## Разработка, тесты и сборка

Требуется [uv](https://docs.astral.sh/uv/) (Python 3.12+).

```powershell
# Установка всех зависимостей (runtime + dev + docs + build)
uv sync --group dev --group docs --group build

# Запуск из исходников
uv run lllarge

# Тесты с покрытием и линтер
uv run pytest -v --cov=lllarge
uv run ruff check src tests

# Локальный просмотр документации MkDocs
uv run mkdocs serve

# Сборка standalone Windows .exe
./scripts/build_windows.ps1 -Version 0.3.0
```

## Лицензия

[MIT](LICENSE)
