# Локальная база состояния (SQLite)

## Импорт Smart Switch с версии 0.19.0

При обновлении добавляются nullable-поле `items.smart_json` с параметрами источника, датой, версией и результатами сверки, а также три таблицы. Старые очереди работают без новых атрибутов. Тип `motion_clip` хранит диапазон в исходном файле, контрольную сумму и отдельную квитанцию. В сводке `derived` показывает дополнительные передаваемые ресурсы.

- `motion_still` и `motion_movie` ссылаются на один исходный путь и содержат собственные контрольные суммы, размеры и квитанции. Общий `content_identifier` связывает пару. В `smart_json` хранятся `source_sha256`, `motion_range`, `motion_time_us` и результат проверки `live_status`. Исходный файл учитывается один раз, квота и прогресс учитывают каждую передаваемую часть.
- `smart_plans` хранит выбранные корни, опции, ревизию и признак подтверждения. Закрытие задачи удаляет план и детали Smart Switch из строк очереди.
- `smart_collections` хранит локальные связи подтверждённого объекта с папками, версиями и отметками для конкретного аккаунта. Закрытие задачи не удаляет коллекции. Их можно очистить отдельно в галерее.
- `smart_operations` фиксирует состояние изменений по ключу из аккаунта, типа действия и объекта. При потере ответа перед повтором читаем состояние в облаке.

## Итоговая проверка с версии 0.18.0

Таблица `upload_review` связана с задачей по первичному ключу `job_id`. Режим `mode` принимает значения `auto` (завершение очереди), `check` (ручное обновление каталога), `deep` (потоковая сверка). Поле `recovered` хранит число автоматически возвращённых в очередь объектов, `started` — время первой неполной проверки в секундах Unix, `step` — число уже учтённых сроков. Пауза сохраняет состояние. Подтверждение закрытия задачи хранится только в памяти процесса. См. [ADR-0028](../adr/0028-final-review.md).

## Состав исходной подборки с версии 0.17.0

У новых загрузок поле `scan_recorded` в `jobs.config_json` отмечает полный учёт сканирования. Таблица `scan_exclusions(job_id, reason, path, size_bytes)` хранит только метаданные файлов вне очереди. Причины — `system_file`, `excluded_format` и `still_only`. Если размер недоступен, сохраняется `NULL`. Первичный ключ состоит из идентификатора задачи, причины и пути. Строки записываются в одной транзакции с очередью. Закрытие задачи удаляет эти дополнительные записи.

Таблица добавляется при открытии существующей базы. Старые задачи сохраняют исходную очередь. Приложение не восстанавливает пропуски по текущему состоянию папки. Объём исходников складывается из размеров всех строк `items` и исключённых при сканировании файлов. Повторы уже входят в `items`. Показатели очереди и сверки считают пары Live Photo по одной записи, а сводка считает физические файлы по наличию `companion_path`.

## Зачем вообще нужна БД — простыми словами

!!! info "Главное: БД **не хранит** ваши фото и видео"
    В SQLite записываются **только короткие текстовые строчки-заметки** (путь к файлу, размер, контрольная сумма, статус «загружен / ошибка / ждёт»). Сами фото и видео остаются лежать на месте, без копирования.

Зачем без неё нельзя при загрузке 15 000+ файлов:

1. **Не потерять прогресс при выключении ПК или сбое.** Если на 8 432-м файле пропал свет или перезагрузился Windows, после запуска утилита сразу знает, какие 8 431 файл уже точно в iCloud, и продолжает ровно с 8 432-го.
2. **Повторное использование хешей.** Для неизменившихся файлов хранилище использует сохранённые значения SHA-256.
3. **Не перечитывать всю медиатеку iCloud каждый раз.** Получение списка из десятков тысяч фото из облака Apple занимает несколько минут. БД сохраняет лёгкий «каталог» облака локально, чтобы сверка дубликатов работала быстро.
4. **Надёжность вместо хрупкого JSON-файла.** Обычный текстовый/JSON-файл легко повредить, если электричество пропадёт в момент записи, и его тяжело обновлять 30 000 раз. SQLite в режиме `WAL` (Write-Ahead Logging) — это один компактный файл на диске, который защищён транзакциями и встроен в Python (никаких отдельных серверов БД ставить не нужно).

### Сколько места занимает БД?

| Объём архива | Примерный размер `state.sqlite` |
| :--- | :--- |
| 15 000 файлов *(типовой архив iPhone)* | **~5 – 12 МБ** |
| 100 000 файлов | **~30 – 60 МБ** |

Это меньше одного короткого видео с iPhone — требование «нулевого лишнего расхода диска» полностью соблюдается.

---

## Схема связей (ER-диаграмма)

```mermaid
erDiagram
    JOBS ||--o{ ITEMS : contains
    ITEMS ||--o{ ATTEMPTS : has
    REMOTE_INDEX }o--o| ITEMS : matches
    FILE_HASH_CACHE }o--o| ITEMS : speeds_up

    JOBS {
        text id PK
        text direction
        text service
        text source_root
        text target_root
        text status
        text config_json
        text created_at
        text updated_at
    }

    ITEMS {
        integer id PK
        text job_id FK
        text item_kind
        text primary_path
        text companion_path
        integer total_size_bytes
        text sha256
        text content_identifier
        text status
        text skip_reason
        integer retry_count
        text next_retry_at
        text remote_asset_id
        text last_error_code
        text last_error_message
    }

    ATTEMPTS {
        integer id PK
        integer item_id FK
        integer attempt_no
        text started_at
        text finished_at
        integer http_status
        text error_class
        integer bytes_transferred
        text detail
    }

    REMOTE_INDEX {
        text service PK
        text remote_asset_id PK
        text filename
        integer size_bytes
        text checksum
        text created_at
        text media_type
        text indexed_at
    }

    FILE_HASH_CACHE {
        text normalized_path PK
        integer size_bytes
        integer mtime_ns
        text sha256
        text cached_at
    }
```

---

## Описание таблиц

### 1. `jobs` — задачи переноса

Хранит высокоуровневые задачи (например: «Загрузка `C:\Photos\iPhone_Archive` → iCloud Photos» или «Скачивание альбома → `C:\Photos\iCloud_Export`»).

```sql
CREATE TABLE jobs (
    id              TEXT PRIMARY KEY,          -- UUID задачи
    direction       TEXT NOT NULL,             -- 'upload' | 'download'
    service         TEXT NOT NULL,             -- 'icloud_photos' | 'icloud_drive'
    source_root     TEXT NOT NULL,             -- исходная папка/файл или remote scope
    target_root     TEXT NOT NULL,             -- целевой сервис или локальная папка
    status          TEXT NOT NULL,             -- 'draft' | 'scanning' | 'ready' | 'running' | 'paused' | 'paused_auth' | 'completed' | 'cancelled'
    config_json     TEXT NOT NULL,             -- concurrency, live_photo_mode, filters
    created_at      TEXT NOT NULL,             -- ISO-8601 UTC
    updated_at      TEXT NOT NULL
);
```

### 2. `items` — единицы передачи (файл или пара Live Photo)

Главная рабочая таблица очереди. Для обычного фото/видео `companion_path` пустой (`NULL`); для пары Live Photo `primary_path` указывает на `.HEIC`/`.JPG`, а `companion_path` — на парный `.MOV` с тем же `content_identifier`.

```sql
CREATE TABLE items (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id              TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    item_kind           TEXT NOT NULL,         -- 'file' | 'live_photo_pair'
    primary_path        TEXT NOT NULL,         -- нормализованный путь (NFC) или remote path
    companion_path      TEXT,                  -- путь к .MOV для Live Photo (если есть)
    filename            TEXT NOT NULL,
    total_size_bytes    INTEGER NOT NULL,
    sha256              TEXT,                  -- потоковый хэш primary-файла
    companion_sha256    TEXT,                  -- хэш .MOV части Live Photo (если есть)
    content_identifier  TEXT,                  -- Apple Live Photo UUID (если найден)
    captured_at         TEXT,                  -- дата съёмки из EXIF/QuickTime (ISO-8601)
    status              TEXT NOT NULL,         -- 'discovered' | 'queued' | 'in_progress' | 'verifying' | 'retry_wait' | 'completed' | 'skipped' | 'failed'
    skip_reason         TEXT,                  -- 'in_batch_duplicate' | 'already_uploaded_local' | 'already_in_icloud' | 'filtered'
    retry_count         INTEGER NOT NULL DEFAULT 0,
    next_retry_at       TEXT,                  -- время следующей автопопытки (UTC)
    remote_asset_id     TEXT,                  -- ID объекта в iCloud после загрузки / для скачивания
    upload_uncertain    INTEGER NOT NULL DEFAULT 0,
    pending_master_id   TEXT,                  -- предварительный ID оригинала
    pending_asset_id    TEXT,                  -- предварительный ID записи медиатеки
    last_error_code     TEXT,
    last_error_message  TEXT,
    updated_at          TEXT NOT NULL
);

CREATE INDEX idx_items_job_status ON items(job_id, status);
CREATE INDEX idx_items_job_sha256 ON items(job_id, sha256);
CREATE INDEX idx_items_retry ON items(job_id, status, next_retry_at);
CREATE INDEX idx_pending_confirmations ON items(job_id, status, next_retry_at)
    WHERE pending_asset_id IS NOT NULL;
```

При открытии старой базы приложение добавляет два допускающих NULL столбца без копирования
медиаданных. Одна транзакция сохраняет оба ID и `upload_uncertain = 1`. При возобновлении
очередь сначала проверяет уже зарегистрированные файлы, для которых закончилась пауза.
Завершение записи или явное подтверждение повторной отправки очищает оба поля.
Эти ID не выдаются в ответе API. Подробнее в [ADR-0014](../adr/0014-upload-confirmation.md).

### 3. `attempts` — журнал сетевых попыток

Помогает диагностировать нестабильную сеть и троттлинг Apple (`421`/`429`), отображается в деталях проблемного файла в UI. Старые записи автоматически очищаются по политике хранения (например, хранить последние 50 000 записей).

```sql
CREATE TABLE attempts (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id             INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    attempt_no          INTEGER NOT NULL,
    started_at          TEXT NOT NULL,
    finished_at         TEXT,
    http_status         INTEGER,
    error_class         TEXT,                  -- 'none' | 'transient_network' | 'rate_limit' | 'auth_expired' | 'permanent'
    bytes_transferred   INTEGER NOT NULL DEFAULT 0,
    detail              TEXT
);

CREATE INDEX idx_attempts_item ON attempts(item_id);
```

### 4. `remote_index` — локальный кэш каталога iCloud

Лёгкая копия метаданных объектов, которые уже есть в iCloud, для **Уровня 3 дедупликации** и быстрого просмотра облака перед скачиванием.

```sql
CREATE TABLE remote_index (
    service             TEXT NOT NULL,         -- 'icloud_photos' | 'icloud_drive'
    remote_asset_id     TEXT NOT NULL,
    filename            TEXT NOT NULL,
    size_bytes          INTEGER NOT NULL,
    checksum            TEXT,                  -- серверный checksum / fingerprint Apple (если доступен)
    created_at          TEXT,                  -- дата съёмки / создания (ISO-8601)
    media_type          TEXT NOT NULL DEFAULT 'photo',
    album               TEXT,
    is_live_photo       INTEGER NOT NULL DEFAULT 0,
    indexed_at          TEXT NOT NULL,
    live_video_size_bytes INTEGER,
    live_video_checksum TEXT,
    duration_seconds    INTEGER,               -- длительность ролика, если известна
    PRIMARY KEY (service, remote_asset_id)
);

CREATE INDEX idx_remote_match ON remote_index(service, size_bytes, filename);
CREATE INDEX idx_remote_checksum ON remote_index(service, checksum);
CREATE INDEX idx_remote_gallery ON remote_index(service, created_at DESC, remote_asset_id DESC);
```

В 0.19.0 миграция добавляет `duration_seconds` без изменения старых строк. Обновите каталог, чтобы получить длительность доступных роликов. Индекс `idx_remote_gallery` создаётся при первом запросе галереи в рабочем потоке и учитывается в оценке размера каталога.

Страницы и месяцы читаются через отдельное подключение SQLite только для чтения. Одна транзакция фиксирует аккаунт, ревизию `catalog_state.checked_at` и данные страницы. При равных датах порядок определяется по ID. Объекты с `NULL` вместо даты идут последними. В обоих направлениях продолжение идёт от пары даты и ID, без `OFFSET`. Успешная быстрая проверка меняет только `catalog_checks.verified_at`. До завершения полного обновления видна предыдущая ревизия. Изображения, видеоблоки и ссылки iCloud в БД не попадают.

### 5. `file_hash_cache` — кэш локальных хэшей

Ускоряет повторное сканирование больших папок: если `normalized_path`, `size_bytes` и `mtime_ns` не изменились, `SHA-256` берётся из кэша без повторного чтения гигабайтов с диска.

```sql
CREATE TABLE file_hash_cache (
    normalized_path     TEXT PRIMARY KEY,
    size_bytes          INTEGER NOT NULL,
    mtime_ns            INTEGER NOT NULL,
    sha256              TEXT NOT NULL,
    cached_at           TEXT NOT NULL
);
```

### 6. Принадлежность частичных скачиваний

```sql
CREATE TABLE IF NOT EXISTS download_parts (
    item_id INTEGER PRIMARY KEY REFERENCES items(id) ON DELETE CASCADE,
    file_id TEXT NOT NULL
);
```

Таблица добавляется при открытии базы. Движок создаёт `.lllarge.part` с исключительным доступом на создание и связывает элемент очереди с парой `st_dev:st_ino`. При повторе сверяет идентификатор, тип файла и число жёстких ссылок. После завершения запись удаляется. Для частей от прежних версий без такой записи выполните новый анализ. Он подберёт другое имя и начнёт скачивание заново.

Для новых задач с известным аккаунтом в `jobs.config_json` записывается `account_key` — SHA-256 нормализованного идентификатора аккаунта. Он участвует в проверке истории загрузок и возобновлении задач. Записи прежних версий без ключа не подтверждают загрузку для конкретного аккаунта. После обновления такие файлы могут снова попасть в план.

## Обновление базы в версии 0.4.0

При открытии базы приложение проверяет столбцы через `PRAGMA table_info`. Отсутствующие столбцы добавляются без пересоздания таблиц.

- `items.remote_asset_id` хранит подтверждение фото даже при прерванной отправке MOV. `items.companion_remote_asset_id` хранит подтверждение видео.
- `items.remote_fingerprint` фиксирует версию ресурса при планировании скачивания. Вид элемента `live_photo_video` обозначает видеочасть Live Photo.
- `remote_index.live_video_size_bytes` и `remote_index.live_video_checksum` описывают оригинальное видео. После обновления приложения обновите каталог для заполнения этих полей.
- `resource_hashes` хранит измеренный при скачивании SHA-256 для непрозрачных версий. Ключ состоит из сервиса, аккаунта, ID объекта и вида ресурса. Для повторного использования должны совпасть версия и размер. Смена аккаунта или версии исключает совпадение.

## Настройки надёжности SQLite

При открытии БД принудительно выставляются параметры:

```sql
PRAGMA journal_mode = WAL;          -- устойчивость к крашу + чтение UI во время записи воркера
PRAGMA synchronous = NORMAL;        -- безопасный баланс скорости и сохранности в WAL-режиме
PRAGMA foreign_keys = ON;           -- целостность связей
PRAGMA busy_timeout = 5000;         -- защита от кратковременной блокировки между UI и воркером
```

После аварийного завершения строки `in_progress` и `verifying` возвращаются в `queued`.
Для отправок та же транзакция ставит `items.upload_uncertain` (добавляемое при миграции поле
`INTEGER NOT NULL DEFAULT 0`). Флаг сохраняется при паузе, ошибке, повторном запуске и
массовом повторе. Его снимает подтверждение копии либо явное разрешение отправить один файл.
При новом анализе в том же сервисе и аккаунте приложение переносит эту отметку по SHA-256
основного файла и, для Live Photo, его видеопары. Поиск использует частичный индекс
`idx_uncertain_sha`. Для скачиваний действует [проверка части и докачка](backend-contract.md).

Таблица `transfer_throttles(service TEXT PRIMARY KEY, until_epoch REAL NOT NULL)`
хранит время окончания общей паузы после 421 или 429 в секундах Unix.
При нескольких ответах сохраняется наиболее поздний срок. После запуска
движок вычисляет остаток по системным часам и ждёт по монотонным.
Истёкшая запись не задерживает очередь. Ограничение относится к выдаче
новых элементов очереди, активные передачи продолжаются.

## Чтение истории и отчёты

Список задач включает все открытые карточки. Для возобновления после входа выбираются только идентификаторы задач в состоянии `paused_auth` для соответствующих сервиса и аккаунта. Запрос независим от сортировки списка на экране.

При экспорте отчёта отдельное подключение SQLite в режиме чтения открывает одну транзакцию. Сводка и строки относятся к одному моменту времени. Пока клиент получает данные, SQLite может удерживать страницы WAL. При закрытии потока транзакция завершается. Изменения схемы не потребовались.
