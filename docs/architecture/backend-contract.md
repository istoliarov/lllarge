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


@dataclass(slots=True)
class UploadResult:
    remote_asset_id: str
    verified: bool
    remote_checksum: str | None = None
    remote_size_bytes: int | None = None


class CloudBackend(Protocol):
    service_name: str  # 'icloud_photos' | 'icloud_drive' | 'mock'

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
        on_progress: ProgressCallback | None = None,
    ) -> UploadResult: ...

    # --- 4. Потоковое скачивание (с поддержкой докачки offset) ---
    async def download_asset(
        self,
        remote_asset_id: str,
        part_target_path: Path,
        *,
        resume_offset: int = 0,
        on_progress: ProgressCallback | None = None,
    ) -> int: ...

    # --- 5. Проверка наличия и проверка доступности сети ---
    async def verify_asset(self, remote_asset_id: str) -> RemoteAsset | None: ...
    async def health_check(self) -> bool: ...
```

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
