# Архитектура

Документ описывает целевую архитектуру **lllarge** с учётом принятых [ADR](../adr/index.md).

## Ключевая идея

1. **Local-First приложение с UI:** современный веб-интерфейс в нативном окне (Windows WebView2 → macOS WKWebView) общается с локальным бэкендом на Python (`FastAPI` + `SSE/WebSocket` на `127.0.0.1`).
2. **Изоляция транспорта:** надёжный движок очередей, дедупликации, ретраев и SQLite-состояния полностью отделён от сменных адаптеров iCloud (`icloud_photos`, `icloud_drive`, `mock`).
3. **Read-Only гарантия:** слой работы с локальными источниками при загрузке открывает файлы строго на чтение.

```mermaid
flowchart TD
    UI["Desktop / Local Web UI (очередь 14k+, Dry Run, 2FA, карантин)"]
    API["Local API Server (FastAPI + SSE/WS на 127.0.0.1)"]
    ORCH["Transfer Engine (планировщик, rate limiter, retry/backoff)"]
    SCAN["Scanner, Metadata & Hasher (потоковый обход, EXIF, SHA-256)"]
    DEDUP["Deduplication Engine (SQLite + Remote iCloud Index)"]
    STATE[("State Store: SQLite WAL (jobs, items, attempts, remote_index)")]
    AUTH["Session & Auth Manager (Apple ID, 2FA, trust token)"]
    IFACE["CloudBackend Interface (upload, download, list, verify)"]
    B1["iCloud Photos Adapter (приоритет 1)"]
    B2["iCloud Drive Adapter (приоритет 2)"]
    B3["macOS PhotoKit Adapter (будущее)"]
    B4["Mock / Fault-Injection Adapter (тесты)"]

    UI <--> API
    API --> ORCH
    API --> STATE
    ORCH --> SCAN
    ORCH --> DEDUP
    DEDUP --> STATE
    ORCH --> STATE
    ORCH --> AUTH
    ORCH --> IFACE
    IFACE --> B1
    IFACE --> B2
    IFACE --> B3
    IFACE --> B4
```

## Поток трёхуровневой дедупликации и потоковой передачи

```mermaid
flowchart LR
    F["Локальный файл (read-only, 0 копий на диске)"] --> H["Потоковый размер + SHA-256 + EXIF/Live Photo пара"]
    H --> B{"Уже есть этот SHA-256 в текущей задаче?"}
    B -- Да --> S0["SKIPPED (дубль между папками, напр. Camera Roll / Videos)"]
    B -- Нет --> L{"Есть COMPLETED в локальной SQLite?"}
    L -- Да --> S1["SKIPPED (уже загружен lllarge)"]
    L -- Нет --> R{"Есть точное совпадение в remote_index iCloud?"}
    R -- Да --> S2["SKIPPED (уже есть в iCloud)"]
    R -- Нет --> Q["QUEUED → Потоковая загрузка (64КБ–1МБ буфер) и верификация"]
```

## Жизненный цикл одного файла (State Machine)

Каждый файл в рамках задачи (`job`) проходит через детерминированный конечный автомат. Все переходы фиксируются в SQLite-транзакциях.

```mermaid
stateDiagram-v2
    [*] --> DISCOVERED: сканирование источника
    DISCOVERED --> SKIPPED: дубликат (локальный или в iCloud) / фильтр
    DISCOVERED --> QUEUED: готов к передаче
    QUEUED --> IN_PROGRESS: взят воркером
    IN_PROGRESS --> VERIFYING: байты переданы
    IN_PROGRESS --> RETRY_WAIT: сбой сети / 421 / 429 / 5xx
    RETRY_WAIT --> QUEUED: backoff истёк и сеть доступна
    RETRY_WAIT --> PAUSED_AUTH: истекла сессия / требуется 2FA
    PAUSED_AUTH --> QUEUED: пользователь обновил сессию в UI
    VERIFYING --> COMPLETED: целостность и метаданные подтверждены
    VERIFYING --> RETRY_WAIT: ошибка проверки
    IN_PROGRESS --> FAILED: фатальная ошибка формата / исчерпаны попытки
    FAILED --> QUEUED: кнопка «Повторить ошибки»
    COMPLETED --> [*]
    SKIPPED --> [*]
```

## Структура локального рабочего каталога

Все рабочие файлы утилиты хранятся отдельно от папок с фотографиями пользователя и занимают считанные мегабайты:

```text
<app-data-dir>/lllarge/
├── state.sqlite          # БД задач, файлов, хэшей, remote_index и попыток (~5–25 МБ)
├── sessions/             # Защищённые токены сессий / cookies
├── logs/                 # Ротируемые логи (текст + JSONL, с жёстким лимитом размера)
└── reports/              # Экспортируемые отчёты (CSV / JSON)
```

## Детальные спецификации архитектуры

- [Локальная база состояния (SQLite)](state-database.md) — зачем нужна БД, ER-диаграмма, SQL-схемы таблиц и оценка размера.
- [Контракт бэкенд-адаптеров (`CloudBackend`)](backend-contract.md) — интерфейс потоковой передачи, таксономия ошибок и zero-copy инварианты.
- [Спецификация UI и локального API](ui-specification.md) — экраны приложения (`Dry Run`, монитор очереди, карантин, 2FA) и REST/SSE контракты.
