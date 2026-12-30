# Участие в проекте

[English](CONTRIBUTING.md) · **Русский**

Начните с [руководства](docs/guide/ru.md) или [описания архитектуры](docs/architecture/overview.md). Обсуждения и отчёты об ошибках принимаются на русском и английском.

## Изменения и проверка

1. Создайте ветку от `master`. Проверьте, что для коммитов выбран GitHub `noreply`.
2. Установите Python 3.12–3.15 и uv. Выполните `uv sync --locked --group dev --group docs --group build`.
3. Для проверки интерфейса запустите `uv run --no-sync lllarge --mock`. Облако в этом режиме существует в памяти. Используйте только синтетические файлы и отдельную пустую папку назначения.
4. Добавьте тесты. Для текстов интерфейса обновите оба JSON в `src/lllarge/locales` и обе версии инструкций в `docs/guide`. Для тестов JavaScript нужен Node.js.
5. Выполните проверки ниже. Если округлённое покрытие изменилось, добавьте обновлённый `assets/coverage.svg` в тот же коммит. CI сверяет его с измерением на Windows в Python 3.13.

```powershell
uv run --no-sync ruff format --check src tests scripts
uv run --no-sync ruff check src tests scripts
uv run --no-sync coverage run --source=lllarge -m pytest -v
uv run --no-sync coverage report -m
uv run --no-sync python scripts/coverage_badge.py
uv run --no-sync zensical build --strict
uv run --no-sync python scripts/check_dependencies.py --offline
```

## Документация и сборка

Основной [README.md](README.md) написан на английском, [README.ru.md](README.ru.md) — на русском. Обновляйте обе версии вместе. В начале каждого файла сохраните ссылку на перевод, а в инструкциях используйте названия кнопок и ссылки на руководство на языке файла.

Конфигурация сайта хранится в [mkdocs.yml](mkdocs.yml). Проект использует Zensical для просмотра и сборки. Локальный сервер запускается командой `uv run --no-sync zensical serve`.

GitHub Pages публикует [сайт](https://istoliarov.github.io/lllarge/) из каталога `docs/` в `master` через Jekyll. Главные страницы (`index.md`, `ru/index.md`) и оба руководства используют те же исходники, что и Zensical. На главной сайт выбирает язык браузера и запоминает ручной выбор в браузере. Прямые ссылки на руководства сохраняют язык из адреса. Одинаковые идентификаторы разделов в обоих руководствах нужны для переключения языка без потери места. При изменении адресов проверьте оба README, `docs/sitemap.xml` и языковые ссылки в `docs/_layouts/default.html`. Технические разделы и прототип исключены из публичного сайта в `docs/_config.yml`.

Для повторной проверки опубликованных страниц откройте в GitHub Actions **Check public guides → Run workflow** и выберите `master`. Проверка читает сайт без авторизации и сверяет доступность страниц, адреса в карте сайта и ссылки между переводами.

Для форматирования выполните `uv run --no-sync ruff format src tests scripts`. В Windows для сборки выполните `powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\build_windows.ps1`. Скрипт проверяет EXE на изолированных данных. Каталоги сборки и служебные файлы не входят в коммит.

В описании PR укажите проблему, поведение до и после изменений и выполненные проверки. Используйте Conventional Commits. Подробные правила приведены в [AGENTS.md](AGENTS.md). Изменения распространяются по [лицензии проекта](LICENSE).

## Где искать код

- `src/lllarge/web/routes` содержит обработчики API. Панели, стили и сценарии интерфейса находятся в `web/static`. Добавляйте новые фрагменты в `index.html` в порядке загрузки.
- В `engine` планировщик выдаёт работу, а `attempt.py` координирует отдельную попытку. Папка `backends` содержит реализации облачного протокола.
- В `db` находится хранилище SQLite. Публичные методы доступны через `StateStore`. Для тестов используйте временный каталог и синтетические данные.
- О проблемах безопасности сообщайте [приватно](SECURITY.ru.md).
