# Проверка прямых зависимостей

На 27 декабря 2026 года (UTC) **18 из 18** выбранных проектов имеют как минимум
1 000 звёзд и коммит в основной ветке за последние 30 дней. Сюда входят 8 пакетов
приложения, 7 пакетов разработки, сборки и документации, а также Hatchling, uv
и действие GitHub Actions для Python.

У вложенных пакетов отдельные результаты. Из [71 транзитивной зависимости](transitive-dependencies.md)
обоим критериям соответствуют 20, ещё 50 не проходят проверку, для одной нет данных на GitHub.
Перечень включает инструменты разработки и пакеты для других ОС. Например,
`icloudpd` устанавливает `srp`, `keyring` и `fido2`. Модуль обновлений обращается к публичным
релизам без авторизации. Код сохранения пароля Apple из консольной утилиты не используется.

## Состав локальной сборки Windows

Для анимации страниц приложение использует Web Animations API браузера. Сторонняя библиотека GSAP в текущую сборку не входит.

В тестовой сборке x64 от 27 декабря пути файлов из списков PyInstaller
`PKG-00.toc` и `PYZ-00.toc` сопоставлены с файлами установленных дистрибутивов.
Найдены восемь прямых пакетов приложения, загрузочные компоненты PyInstaller и
**44 вложенных пакета**. Из вложенных оба критерия проходят 14, остальные 30 перечислены ниже.
Учитывается и код, который может не вызываться при обычной работе.

- `annotated-doc`, `annotated-types`, `certifi`, `cffi`, `charset-normalizer`, `clr-loader`,
  `fido2`, `h11`, `idna`, `itsdangerous`
- `jaraco-classes`, `jaraco-context`, `jaraco-functools`, `keyring`, `markupsafe`,
  `packaging`, `proxy-tools`, `pyinstaller-hooks-contrib`, `pythonnet`, `pytz`
- `pywin32-ctypes`, `setuptools`, `six`, `srp`, `tomli`, `truststore`, `typing-extensions`,
  `typing-inspection`, `tzdata`, `tzlocal`

Это оценка состава конкретного EXE по файлам Python. Она не включает системные
библиотеки Windows и компоненты, встроенные в другие пакеты. Например,
`pyicloud_ipd` учитывается в составе проекта `icloudpd`. Удаление обязательных
вложенных пакетов ломает работу зависимых библиотек. Без `keyring` пакет
`icloudpd` не импортируется, что выявил тест запуска EXE.

## Снимок GitHub

Звёзды взяты из поля `stargazers_count`, дата — из `commit.committer.date`
последнего коммита основной ветки. У каждого репозитория проверен признак архива.
В таблице указана активность проекта. Фактические версии и контрольные суммы установленных
пакетов фиксирует `uv.lock`.

| Репозиторий | Звёзды | Коммит |
|---|---:|---|
| [tox-dev/platformdirs](https://github.com/tox-dev/platformdirs) | 1018 | [2026-12-19](https://github.com/tox-dev/platformdirs/commit/17cc55352f) |
| [fastapi/fastapi](https://github.com/fastapi/fastapi) | 105800 | [2026-12-27](https://github.com/fastapi/fastapi/commit/daed8bb9bb) |
| [r0x0r/pywebview](https://github.com/r0x0r/pywebview) | 6214 | [2026-12-17](https://github.com/r0x0r/pywebview/commit/3b5606715b) |
| [pydantic/pydantic](https://github.com/pydantic/pydantic) | 30516 | [2026-12-27](https://github.com/pydantic/pydantic/commit/9b7d695f1a) |
| [Kludex/uvicorn](https://github.com/Kludex/uvicorn) | 11234 | [2026-12-19](https://github.com/Kludex/uvicorn/commit/2a9369d442) |
| [facelessuser/pymdown-extensions](https://github.com/facelessuser/pymdown-extensions) | 1139 | [2026-12-27](https://github.com/facelessuser/pymdown-extensions/commit/4bc7adc6cd) |
| [pydantic/httpx2](https://github.com/pydantic/httpx2) | 1743 | [2026-12-24](https://github.com/pydantic/httpx2/commit/67b97af8c1) |
| [psf/requests](https://github.com/psf/requests) | 55042 | [2026-12-26](https://github.com/psf/requests/commit/411597aec6) |
| [pytest-dev/pytest](https://github.com/pytest-dev/pytest) | 15078 | [2026-12-27](https://github.com/pytest-dev/pytest/commit/eccdf3e55b) |
| [pytest-dev/pytest-asyncio](https://github.com/pytest-dev/pytest-asyncio) | 1677 | [2026-12-27](https://github.com/pytest-dev/pytest-asyncio/commit/b8d01d3bcf) |
| [astral-sh/ruff](https://github.com/astral-sh/ruff) | 52255 | [2026-12-27](https://github.com/astral-sh/ruff/commit/a902178082) |
| [pyinstaller/pyinstaller](https://github.com/pyinstaller/pyinstaller) | 13171 | [2026-12-23](https://github.com/pyinstaller/pyinstaller/commit/fc93241662) |
| [pypa/hatch](https://github.com/pypa/hatch) | 7351 | [2026-12-22](https://github.com/pypa/hatch/commit/8ba1ac26ed) |
| [astral-sh/uv](https://github.com/astral-sh/uv) | 93952 | [2026-12-24](https://github.com/astral-sh/uv/commit/26bb5c78b0) |
| [zensical/zensical](https://github.com/zensical/zensical) | 6519 | [2026-12-24](https://github.com/zensical/zensical/commit/458f6a9d91) |
| [icloud-photos-downloader/icloud_photos_downloader](https://github.com/icloud-photos-downloader/icloud_photos_downloader) | 12668 | [2026-12-27](https://github.com/icloud-photos-downloader/icloud_photos_downloader/commit/3801d2676c) |
| [actions/setup-python](https://github.com/actions/setup-python) | 2267 | [2026-12-10](https://github.com/actions/setup-python/commit/bb5e5575e1) |
| [coveragepy/coveragepy](https://github.com/coveragepy/coveragepy) | 3443 | [2026-12-27](https://github.com/coveragepy/coveragepy/commit/5cd0af5ccd) |

## Что изменилось

- [timlaing/pyicloud](https://github.com/timlaing/pyicloud) имел 198 звёзд.
  У [picklepete/pyicloud](https://github.com/picklepete/pyicloud) 2 876 звёзд,
  последняя отправка изменений в репозиторий датирована октябрём 2024 года.
  Выбор транспорта и переход описаны в [ADR-0015](../adr/0015-icloudpd.md).
- Из двух клиентов для обновлений оставлен `httpx2`. У `encode/httpx` не было
  отправок изменений после 26 ноября. Для передачи медиа используется `requests`.
- Документацию из `mkdocs.yml` собирает Zensical. В `mkdocs/mkdocs` последняя
  отправка изменений датирована октябрём 2025 года. Вместо плагина `pytest-cov`
  с последним коммитом в октябре 2026 года покрытие измеряет непосредственно Coverage.py.
- В CI получение исходников выполняют системные Git и GitHub CLI. Действие
  `actions/checkout` на дату проверки имело последний коммит в основной ветке
  и релиз в июле. Пакет uv устанавливается через Python. У действия
  `astral-sh/setup-uv` было 945 звёзд.

## Повторная проверка

```powershell
uv run --no-sync python scripts/check_dependencies.py --offline
uv run --no-sync python scripts/check_dependencies.py
```

Первая команда сопоставляет пакеты и действия с репозиториями без сети.
Вторая проверяет звёзды и дату коммита через публичный API GitHub. Если коммит
старше 30 дней, учитывается опубликованный за этот срок релиз. Неизвестный источник,
архив, недостаточная активность, нехватка звёзд или недоступный ответ прерывают проверку.
В CI проверка метрик выполняется при отправке в `master`, а для pull request
достаточно локального сопоставления. К приложению этот скрипт не подключён.

Число звёзд и дата коммита не гарантируют качество конкретной версии.
При обновлении проверяем изменения формата сессии, совместимость с Windows,
состав EXE и поведение при потере ответа после отправки файла.
