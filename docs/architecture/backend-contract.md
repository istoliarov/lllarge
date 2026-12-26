# Контракт бэкенд-адаптеров (`CloudBackend`)

Чтобы ядро утилиты (очередь, дедупликация, ретраи, UI, SQLite) **не зависело от деталей протоколов Apple**, всё общение с облаком проходит через единый асинхронный интерфейс `CloudBackend`.

## Зачем нужен единый контракт

- Движок обращается к одному интерфейсу для входа, чтения каталога и копирования в обоих направлениях. Удаление оригиналов в контракт не входит.
- Можно добавить `iCloudDriveAdapter` или нативный `MacOSPhotoKitAdapter` без переписывания очереди.
- Сбои сети, `429 Too Many Requests`, истечение сессии и неполные скачивания воспроизводятся локально на `MockFaultInjectionBackend` с синтетическими файлами.

---

## Интерфейс `CloudBackend` (концепт на Python)

```python
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from lllarge.backends.bandwidth import BandwidthLimiter


ProgressCallback = Callable[[int, int], None]  # (bytes_done, total_bytes)


@dataclass(slots=True)
class AuthState:
    authenticated: bool
    requires_2fa: bool
    remember: bool = True
    two_factor_delivery: str | None = None
    two_factor_retry_after: int = 0
    account_hint: str | None = None
    web_access_ok: bool | None = None
    session_expires_at: str | None = None


@dataclass(slots=True)
class RemoteAsset:
    remote_asset_id: str
    filename: str
    size_bytes: int
    checksum: str | None
    created_at: str | None
    media_type: str  # 'photo' | 'video' | 'live_photo' | 'file'
    is_live_photo: bool = False
    live_video_size_bytes: int | None = None
    live_video_checksum: str | None = None


@dataclass(slots=True)
class UploadResult:
    remote_asset_id: str
    verified: bool = True
    remote_checksum: str | None = None
    remote_size_bytes: int | None = None
    is_duplicate: bool = False
    companion_remote_asset_id: str | None = None


class CloudBackend(Protocol):
    service_name: str  # 'icloud_photos' | 'icloud_drive' | 'mock'
    bandwidth: BandwidthLimiter

    # --- 1. Авторизация и сессия ---
    async def get_auth_state(self) -> AuthState: ...
    async def login(self, apple_id: str, password: str, *, remember: bool = True) -> AuthState: ...
    async def resend_2fa_code(self) -> AuthState: ...
    async def submit_2fa_code(self, code: str) -> AuthState: ...
    async def logout(self) -> None: ...
    async def close(self) -> None: ...

    # --- 2. Индексация облака (для дедупликации и выбора на скачивание) ---
    def iter_remote_assets(self) -> AsyncIterator[RemoteAsset]: ...

    # --- 3. Потоковая загрузка (strictly read-only, 0 копий на диске) ---
    async def upload_file(
        self,
        source_path: Path,
        *,
        on_progress: ProgressCallback | None = None,
    ) -> UploadResult: ...

    async def upload_live_photo_pair(
        self,
        still_path: Path,
        video_path: Path,
        *,
        content_identifier: str | None = None,
        confirmed_still_id: str | None = None,
        on_still_confirmed: Callable[[str], None] | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> UploadResult: ...

    # --- 4. Потоковое скачивание (с поддержкой докачки offset) ---
    async def download_asset(
        self,
        remote_asset_id: str,
        part_target_path: Path,
        *,
        resume_offset: int = 0,
        live_video: bool = False,
        expected_fingerprint: str | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> int: ...

    # --- 5. Проверка наличия и проверка доступности сети ---
    async def verify_asset(self, remote_asset_id: str) -> RemoteAsset | None: ...
    async def health_check(self) -> bool: ...
```

Один экземпляр `BandwidthLimiter` распределяет заданное число байтов в секунду между потоками. Адаптер iCloud читает тело запроса блоками до 64 КиБ. Для скачивания он запрашивает `original` или `original_video` и сверяет доступный идентификатор версии до записи.

---

## Единая таксономия ошибок

Адаптер переводит известные ошибки транспорта и ответы Apple в исключения, по которым `TransferEngine` выбирает действие.

| Класс исключения | Примеры причин | Реакция движка (`Transfer Engine`) |
| :--- | :--- | :--- |
| `TransientNetworkError` | Обрыв TCP, таймаут, HTTP `408` или `5xx`, неполное скачивание | Файл переходит в `retry_wait`. Движок увеличивает задержку с небольшим случайным смещением и проверяет связь через `health_check()` во время ожидания |
| `RateLimitError(retry_after)` | HTTP `421` или `429` | Движок откладывает новые запросы копирования с учётом `Retry-After`. При отсутствии интервала применяет задержку адаптера или обычный расчёт повтора |
| `AuthExpiredError` | HTTP `401` или `403`, истёкшая сессия | Текущий элемент возвращается в `queued`, задача переходит в `paused_auth`. Для продолжения требуется вход в тот же аккаунт |
| `PermanentAssetError` | Изменился исходник, нет подтверждения загрузки, имя назначения занято | Только этот элемент переходит в `failed`. Очередь продолжает копировать остальные файлы |

После исчерпания попыток временная ошибка также переводит элемент в `failed`. При паузе и отмене движок прекращает выдачу новых файлов и дожидается уже начатых операций. Подтверждённые копии сохраняются. Повтор ошибок отменённой задачи отклоняется до изменения очереди.

Для диагностики события `network_offline`, `auth_expired` и `item_failed` передают `http_status`, если он известен. [Журнал в интерфейсе](overview.md) использует числовой статус и заранее определённые сообщения. Текст исключения и содержимое ответа сервера в этот журнал не записываются.

---

## Копирование в iCloud

Движок проверяет соответствие исходников плану. Если в плане указан SHA-256, движок ищет хеш в кэше по нормализованному пути, размеру и времени изменения. При отсутствии записи вычисляет хеш потоком. Если хеши различаются, копирование этого элемента останавливается до повторной проверки.

Адаптер читает источник напрямую блоками, без записи копий на диск и загрузки целого файла в память. Критерии подтверждения описаны в [ADR-0005](../adr/0005-transfer-confirmation.md). Нужны `verified=True`, непустой `remote_asset_id` и совпадающий `remote_size_bytes`. Если ответ содержит сопоставимый SHA-256, движок сверяет его с планом. Если Apple не подтвердила идентификатор и размер после отправки, перед повтором пользователю следует проверить результат в iCloud.

Для Live Photo адаптер отправляет снимок и MOV по отдельности. После подтверждения снимка `on_still_confirmed` сохраняет его идентификатор в SQLite. При повторе с `confirmed_still_id` адаптер отправляет только MOV. Для завершения нужны оба идентификатора и верный суммарный размер. Объединение файлов в одну Live Photo в медиатеке Apple не гарантировано.

## Скачивание без перезаписи

1. **Проверка назначения.** Движок сверяет родительскую папку и имя с планом, проверяет, что итоговое имя свободно, и пытается создать `<имя>.lllarge.part` в режиме `xb`. Привязка к элементу очереди хранится в SQLite по паре `st_dev` и `st_ino`. Если часть уже существует, для докачки подходит обычный файл с одной жёсткой ссылкой и подтверждённой принадлежностью этому элементу.
2. **Докачка.** Для неполной копии адаптер передаёт смещение через `Range`. Ответ `206` должен подтверждать начало и конец диапазона, полный размер и длину уже записанной части. Ответ `200` означает запись с начала. Адаптер проверяет `Content-Length`, если заголовок есть, и возвращает общий размер с учётом докачки. Ошибочный диапазон или обрыв потока приводит к повтору.
3. **Проверка содержимого.** Движок повторно проверяет файловый идентификатор, фактический размер, число байтов из ответа адаптера и ожидаемый размер, если он известен. При наличии SHA-256 в плане сверяет его с содержимым файла. Для непрозрачного идентификатора версии локальный SHA-256 сохраняется для последующих проверок только после успешного сохранения копии.
4. **Сохранение под свободным именем.** Движок использует `os.replace` только для перемещения проверенной части в служебный подкаталог `.lllarge-*` на том же томе. Он ещё раз сверяет идентификатор, размер и время изменения, затем по возможности восстанавливает `mtime` по дате съёмки. В Windows итоговое имя создаётся через `os.rename`, в остальных системах — через `os.link` с последующим удалением служебной ссылки. Обе операции отказываются заменять существующий файл.

Если другая программа заняла имя между проверкой и сохранением, её файл остаётся на месте. Движок пытается вернуть часть под исходным именем `.lllarge.part` с той же защитой от перезаписи. Если и оно занято, файл может остаться в служебном подкаталоге. Для выбора свободного имени требуется повторная проверка папки.

---

## Реализации

| Адаптер | Статус | Назначение |
| :--- | :--- | :--- |
| `MockFaultInjectionBackend` | Реализован | Автономные тесты и деморежим, имитация ошибок сети и сессии |
| `ICloudPhotosBackend` | Реализован | Основной адаптер медиатеки «Фото» |
| `ICloudDriveAdapter` | Пост-MVP | Опциональная работа с папками iCloud Drive |
| `MacOSPhotoKitAdapter` | Фаза 4 | Опциональный нативный драйвер под macOS |
