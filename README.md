<p align="center">
  <img src="assets/lllarge-icon.png" width="92" height="92" alt="lllarge">
</p>

<h1 align="center">lllarge · iCloud Photos transfer for Windows</h1>

<p align="center">
  <strong>Загружайте фото и видео в iCloud с компьютера и скачивайте оригиналы на любой диск.</strong><br>
  Upload folders to iCloud Photos or download originals in bulk without syncing your PC.
</p>

<p align="center">
  <a href="https://github.com/istoliarov/lllarge/releases/latest"><img alt="Latest release" src="https://img.shields.io/github/v/release/istoliarov/lllarge?label=release&amp;color=1667c5"></a>
  <a href="https://github.com/istoliarov/lllarge/actions/workflows/ci.yml"><img alt="CI on master" src="https://github.com/istoliarov/lllarge/actions/workflows/ci.yml/badge.svg?branch=master"></a>
  <a href="https://github.com/istoliarov/lllarge/actions/workflows/ci.yml"><img alt="Test coverage" src="assets/coverage.svg"></a>
  <a href="https://github.com/istoliarov/lllarge/releases"><img alt="Windows x64" src="https://img.shields.io/badge/Windows-x64-0078d4"></a>
  <a href="pyproject.toml"><img alt="Python 3.12–3.15" src="https://img.shields.io/badge/Python-3.12%E2%80%933.15-3776ab?logo=python&amp;logoColor=white"></a>
  <a href="LICENSE"><img alt="lllarge Attribution License" src="https://img.shields.io/badge/license-attribution-53647b"></a>
</p>

<p align="center">
  <a href="https://github.com/istoliarov/lllarge/releases/latest"><strong>Скачать lllarge · Download for Windows x64</strong></a>
  &nbsp; · &nbsp; <a href="https://istoliarov.github.io/lllarge/guide/ru/">Как пользоваться</a>
  &nbsp; · &nbsp; <a href="https://istoliarov.github.io/lllarge/guide/en/">English guide</a>
  &nbsp; · &nbsp; <a href="CHANGELOG.md">Что нового</a>
</p>

---

**lllarge** — бесплатная программа для массового переноса фото и видео между Windows и «Фото iCloud». Вы сами выбираете папки и направление копирования. Если потом удалить файл из исходной папки, это не удалит его копию в iCloud.

| [Загрузить фото в iCloud с ПК](docs/guide/ru.md#upload) | [Скачать оригиналы из iCloud](docs/guide/ru.md#download) | [Продолжить передачу](docs/guide/ru.md#resume) |
| --- | --- | --- |
| Добавьте папки с нескольких дисков. Перед отправкой проверьте объём и возможные дубли. | Выберите отдельные фото и видео или все результаты поиска. Сохраните их сразу на внешний диск. | Поставьте задачу на паузу или сверните приложение в трей. Очередь сохраняется на компьютере. |

**Using Windows with an external drive?** [Upload photos and videos to iCloud](docs/guide/en.md#upload) straight from the drive, or [download iCloud Photos to your PC](docs/guide/en.md#download). The free desktop app checks for duplicates and lets you [pause and resume transfers](docs/guide/en.md#resume). You don't need iCloud for Windows or a second copy of the library on C.

> Независимое приложение для «Фото iCloud». Для работы не требуется «iCloud для Windows». Доступ к медиатеке зависит от веб-сервисов Apple. Перед большой передачей проверьте несколько фото и видео и сохраните резервную копию.

## Как загрузить фото в iCloud с компьютера

1. Откройте [последний выпуск](https://github.com/istoliarov/lllarge/releases/latest) и скачайте `lllarge-v<версия>-windows-x64.exe` из **Assets**. Можно установить приложение или запустить его без установки.
2. Откройте **Аккаунт**, войдите с Apple ID и подтвердите вход. Сменить язык можно в **Настройки → Оформление → Язык** или **Settings → Appearance → Language**.
3. Выберите **Новая задача → В iCloud → Добавить папку → Проверить**. Посмотрите, сколько файлов будет пропущено, и нажмите **Загрузить**.
4. Откройте **Задачи** для проверки прогресса. Крестик сворачивает окно в трей. Через меню значка можно полностью выйти из приложения.

## Как скачать фото и видео из iCloud на внешний диск

После входа откройте **Новая задача → На компьютер → Обновить**. Отметьте нужные файлы, нажмите **Выбрать папку** и укажите папку на внешнем диске. Нажмите **Скачать**. Для всей выборки снимите отметки, проверьте фильтры и выберите **Скачать все…**.

### Что делать, если на диске C мало места?

Архив на 500 ГБ можно отправить прямо с внешнего диска без промежуточной копии на C. Для работы программы, базы задач и журнала понадобится немного свободного места. [Служебные данные тоже можно хранить на другом диске](docs/guide/ru.md#storage).

[Проверка дублей](docs/guide/ru.md#upload) · [Пауза и продолжение](docs/guide/ru.md#resume) · [Ошибки и журнал](docs/guide/ru.md#help)

## Сравнение с конкурентами

| Приложение | Без синхронизации | Отправка в «Фото iCloud» | Скачивание на ПК |
| --- | :---: | --- | --- |
| **lllarge** · [бесплатно](LICENSE) | **Да** | **Папки с разных дисков без временных копий** | **В любую папку, с докачкой** |
| [iCloud для Windows](https://support.apple.com/ru-ru/guide/icloud-windows/icw9f0ba665f/icloud) | Нет | Через папку «Фото iCloud» | [Оригиналы по запросу](https://support.apple.com/ru-ru/118445) |
| [iCloud.com](https://support.apple.com/ru-ru/guide/icloud/mmb5dbaf376f/icloud) | Да | Выбор файлов в браузере | [До 1000 объектов за раз](https://support.apple.com/ru-ru/111762) |
| [Skykeep](https://github.com/YashwanthKamireddi/Skykeep) · GPL-3.0 | Да | Из папки, [до 500 МиБ на файл](https://github.com/YashwanthKamireddi/Skykeep/blob/8b74711434dcbac7b64447fc08799275791e4e85/crates/quince-icloud/src/photos_upload.rs#L17-L100) | Альбом или вся медиатека |
| [Skyfold](https://github.com/zoranmod/skyfold/blob/v1.6.0/README.md#L30-L39) · GPL-3.0 | Нет | Из одной отслеживаемой папки | Автоматически в ту же папку |
| [iCloud Gallery Sync](https://github.com/Aaaa5458/icloud-gallery-sync/blob/bddbe15a74423b5a1b684fa620cafe9f42b5fe4b/src/igsync/cli.py#L59-L105) · MIT | Да | Из папок через Python | В указанную папку |
| [iCloud Desk](https://github.com/CanderFlower/icloud-desk) · MIT | Да | [Временная копия всей партии](https://github.com/CanderFlower/icloud-desk/blob/4877d60a6683222712d343f1cc41254e18dbc3fe/app/routes/photos.py#L193-L215) | Выгрузка оригиналов |
| [PhotoKeeper](https://photokeeper.app/en/) · платно | Да | [Папки и Live Photos](https://photokeeper.app/en/guides/upload-live-photos-icloud-windows/) | На диск, в том числе по расписанию |
| [CopyTrans Cloudly](https://www.copytrans.net/copytranscloudly/) · платно | Да | Выбранные фото и видео | На диск или NAS |
| [Blober](https://blober.io/kb/docs/providers/icloud) · платно | Да | [Потоком с диска](https://blober.io/transfer/local-to-icloud) | [В локальную папку](https://blober.io/transfer/icloud-to-local) |
| [icloudpd](https://github.com/icloud-photos-downloader/icloud_photos_downloader) · MIT | Да | Нет | [Разово или регулярно](https://github.com/icloud-photos-downloader/icloud_photos_downloader/blob/master/docs/mode.md) |

<details>
<summary><strong>Как проходят проверка и массовое копирование</strong></summary>


- **Поиск дублей.** lllarge сравнивает SHA-256 файлов в очереди, использует свежий каталог iCloud или историю аккаунта при выключенной облачной сверке. По умолчанию каталог обновляется перед составлением плана. Если точная сверка невозможна, приложение предупредит о риске повторов.
- **После загрузки.** Откройте «Посмотреть дубли» в карточке задачи. Для проверки всей медиатеки выберите «Настройки» → «Хранилище» → «Найти дубли в iCloud». Просмотр не удаляет файлы. Для обновления каталога во время передачи сначала поставьте задачу на паузу.
- **Каталог iCloud.** В разделе «Настройки» → «Хранилище» видны размер индекса, ход обновления и время проверок. На широком экране раздел можно открыть по строке индекса слева внизу. Кнопка «Обновить сейчас» запрашивает только метаданные. По умолчанию каталог обновляется примерно раз в час в простое. Отключение фонового обновления сохраняет проверку перед отправкой.
- **Live Photos.** Программа сопоставляет фото и MOV в одной папке по идентификатору Apple, затем по имени. Видео отправляется отдельно после подтверждения снимка. **Apple может показать пару как два объекта.** При скачивании по умолчанию сохраняются обе части с общей основой имени.
- **Восстановление после сбоев.** При ответах HTTP 421, 429 и 503 программа увеличивает паузу между попытками и учитывает `Retry-After`. Ошибка отдельного файла не останавливает очередь. Прерванная отправка одного файла может начаться с первого байта.
- **Диагностика 503.** Откройте «Настройки» → «Посмотреть журнал» → «Статистика iCloud за сеанс». Таблицы показывают полезную скорость по числу передач и интервалам запросов. Введите «Запрос» в поиске и раскройте запись, чтобы увидеть этап, код Apple и паузу, если сервер её указал.
- **Скорость после 503.** Приложение выдерживает паузу iCloud и проверяет доступность одной передачей. Одиночный 503 сохраняет интервал запросов. Если в течение минуты приходит новый отказ, интервал увеличивается вплоть до 4 секунд. Пауза, которую требует iCloud, может быть дольше.
- **Подбор скорости.** После одиночного 503 и успешной контрольной передачи «Авто» сразу возвращает второй поток. При ускорении есть промежуточный шаг 0,75 с. Третий поток проверяется минуту с интервалом запросов 1 с. Для сравнения учитываются до трёх минут подтверждённых передач и время недавнего восстановления. При приросте меньше 8% приложение возвращает предыдущий лимит.
- **Спорные регистрации.** После 503 без идентификаторов приложение может найти кандидата по контрольной сумме из квитанции. Для проверки оно читает оригинал потоком. Если подтвердить копию сразу не удалось, запись остаётся на итоговую сверку. В журнале есть отдельные результаты сверки и сводка типов и размеров ответов HTTP 503.
- **Докачка.** lllarge пишет данные в `*.lllarge.part` рядом с будущим файлом и может продолжить скачивание, если сервер поддерживает HTTP `Range`. После проверки размера файл получает окончательное имя. Существующий файл пропускается только при совпадении размера и SHA-256.
- **Долгие передачи.** По умолчанию lllarge не даёт компьютеру уснуть во время копирования. В настройках можно задать общий лимит скорости отправки и скачивания в МиБ/с. Пустое поле снимает ограничение.

</details>

<details>
<summary><strong>Архитектура приложения</strong></summary>


```mermaid
flowchart LR
    UI["Desktop Web UI (127.0.0.1)"] <--> API["FastAPI + SSE"]
    API --> ENG["Transfer Engine (Backoff, Anti-Sleep, Range)"]
    ENG --> DB[("SQLite WAL (jobs, items, remote_index)")]
    ENG --> SCAN["Read-Only Scanner + 3-Level Dedup"]
    ENG --> BE["CloudBackend (iCloudPhotos / Mock)"]
```

</details>

## Обновления и диагностика

В **Настройки → Приложение → Обновления** нажмите **Проверить сейчас**. Для публичных релизов вход в GitHub не нужен. После проверки SHA-256 выберите установку с перезапуском или при выходе.

Если приложение ждёт подтверждения iCloud, дождитесь итоговой сверки. Перед ручной повторной отправкой проверьте медиатеку. Видео из Live Photo может появиться отдельно от снимка.

Для диагностики выберите **Настройки → Приложение → Диагностика → Посмотреть журнал → Экспорт журнала**. Проверьте JSON перед отправкой. Не прикладывайте файлы сессии, базу задач, пароли или личные фото.

## Разработка

Для работы из исходников нужны Python 3.12–3.15 и [uv](https://docs.astral.sh/uv/). Пробный запуск использует изолированные данные и имитацию облака.

```powershell
uv sync --locked --group dev --group docs --group build
uv run --no-sync lllarge --mock
```

[Как участвовать](CONTRIBUTING.md) · [Документация проекта](docs/index.md) · [Зависимости](docs/research/dependencies.md) · [Выпуск версии](docs/releases.md) · [Безопасность](SECURITY.md)

## Лицензия · License

© 2026 Igor Stolyarov · [Исходный репозиторий](https://github.com/istoliarov/lllarge)

[lllarge Attribution License](LICENSE). Программа предоставляется «как есть», без гарантий. Изменения разрешены при сохранении имени автора **Igor Stolyarov** и ссылки **https://github.com/istoliarov/lllarge**. При распространении включайте текст лицензии. Для сторонних компонентов действуют их собственные лицензии.

Provided **as is**, without warranty. Modified versions must retain **Igor Stolyarov** and **https://github.com/istoliarov/lllarge**. Include the [license](LICENSE) with copies and distributions.
