# Контракт бэкенд-адаптеров (`CloudBackend`)

Чтобы ядро утилиты (очередь, дедупликация, ретраи, UI, SQLite) **не зависело от деталей протоколов Apple**, всё общение с облаком проходит через единый асинхронный интерфейс `CloudBackend`.

## Зачем нужен единый контракт

- В Фазе 1 (PoC) можно проверить прямой HTTP-транспорт и при необходимости переключиться на гибридный, **не меняя движок и UI**.
- Можно добавить `iCloudDriveAdapter` или нативный `MacOSPhotoKitAdapter` без переписывания очереди.
- Все сценарии сбоев сети, `429 Too Many Requests` и 30 000 файлов тестируются локально на `MockFaultInjectionAdapter` без риска для реального Apple ID.

---

## Интерфейс `CloudBackend` (концепт на Python)

```python
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol


ProgressCallback = Callable[[int, int], None]  # (bytes_done, total_bytes)


@dataclass(slots=True)
class AuthState:
    authenticated: bool
    requires_2fa: bool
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
    verified: bool
    remote_checksum: str | None = None
    remote_size_bytes: int | None = None
    companion_remote_asset_id: str | None = None


class CloudBackend(Protocol):
    service_name: str  # 'icloud_photos' | 'icloud_drive' | 'mock'
    bandwidth: BandwidthLimiter

    # --- 1. Авторизация и сессия ---
    async def get_auth_state(self) -> AuthState: ...
    async def login(self, apple_id: str, password: str) -> AuthState: ...
    async def submit_2fa_code(self, code: str) -> AuthState: ...
    async def logout(self) -> None: ...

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

Один экземпляр `BandwidthLimiter` распределяет заданное число байтов в секунду между потоками. Адаптер iCloud читает тело запроса блоками до 64 КиБ. Для скачивания он запрашивает `original` или `original_video` и сверяет идентификатор версии до записи. Для отправки пары вызывается `on_still_confirmed` после подтверждения первого файла. При наличии `confirmed_still_id` отправляется только MOV.

---

## Единая таксономия ошибок

Адаптер обязан переводить любые низкоуровневые ошибки (`httpx`, TCP, JSON-ответы Apple) в один из 4 строго типизированных классов, по которым `Transfer Engine` принимает решение:

| Класс исключения | Примеры причин | Реакция движка (`Transfer Engine`) |
| :--- | :--- | :--- |
| `TransientNetworkError` | Обрыв TCP, DNS, таймаут, HTTP `408` / `500` / `502` / `503` / `504` | Файл → `retry_wait`; экспоненциальный backoff + jitter; автопроверка `health_check()` и автоматическое продолжение |
| `RateLimitError(retry_after)` | HTTP `421` / `429 Too Many Requests` | Пауза очереди минимум на `retry_after` (или адаптивный интервал), снижение скорости, повтор без потери прогресса |
| `AuthExpiredError` | HTTP `401` / `403`, истёк trust-токен / PCS-сессия | Вся задача → `paused_auth`; UI показывает запрос повторного 2FA; после ввода кода задача продолжается с того же файла |
| `PermanentAssetError` | Неподдерживаемый формат, повреждённый заголовок, файл исчез с диска, отказ сервера по валидации конкретного файла | Только этот файл → `failed` (карантин с понятной причиной); **очередь продолжает загрузку остальных файлов** |

---

## Правило потоковой передачи (Zero-Copy Contract)

Критерии подтверждения передачи описаны в [ADR-0005](../adr/0005-transfer-confirmation.md). Для загрузки обязательны `verified=True`, непустой `remote_asset_id` и совпадающий `remote_size_bytes`. Для пары проверяется каждый ответ Apple, затем передаётся суммарный размер. Отсутствие ответа после регистрации файла требует сверки пользователем.

При докачке ответ `206` должен подтверждать запрошенное смещение и конечный размер в `Content-Range`. Ответ `200` запускает запись с начала. Ошибочный диапазон, обрыв потока или несоответствие длины приводят к повтору. Пауза и отмена прекращают выдачу новых файлов и ждут завершения уже начатых операций.

Для всех реализаций `upload_file` и `upload_live_photo_pair` действует инвариант:

- Адаптер читает `source_path` напрямую через потоковый генератор чанков (`64 КБ – 1 МБ`), **не вызывая `read_bytes()` целиком** и **не создавая временных файлов на диске**.
- Для `download_asset` адаптер пишет напрямую в `part_target_path` в целевой папке пользователя (с `resume_offset` через заголовок `Range`, если сервер поддерживает докачку). После завершения и проверки размера движок атомарно переименовывает `*.lllarge.part` в финальное имя и восстанавливает `mtime`.

---

## Планируемые реализации

| Адаптер | Статус | Назначение |
| :--- | :--- | :--- |
| `MockFaultInjectionAdapter` | Фаза 2 | Автотесты на 30 000 файлов, симуляция обрывов сети, `429`, крэшей |
| `ICloudPhotosAdapter` | Фаза 1 (PoC) → Фаза 3 | Основной адаптер: Медиатека «Фото» (Windows + macOS) |
| `ICloudDriveAdapter` | Пост-MVP | Опциональная работа с папками iCloud Drive |
| `MacOSPhotoKitAdapter` | Фаза 4 | Опциональный нативный драйвер под macOS |
