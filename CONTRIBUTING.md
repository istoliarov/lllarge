# Участие в проекте · Contributing

Начните с [руководства](docs/guide/ru.md) или [описания архитектуры](docs/architecture/overview.md). Обсуждения и отчёты об ошибках принимаются на русском и английском.

Issues and pull requests are welcome in English or Russian. Start with the [English guide](docs/guide/en.md). Target `master` and keep changes focused. Use synthetic data and a mock backend. Do not include real photos, file names, credentials, session data or local paths in commits or reports.

## Изменения и проверка

1. Создайте ветку от `master`. Проверьте, что для коммитов выбран GitHub `noreply`.
2. Установите Python 3.12–3.15 и uv. Выполните `uv sync --locked --group dev --group docs --group build`.
3. Для проверки интерфейса запустите `uv run --no-sync lllarge --mock`. Облако в этом режиме существует в памяти. Используйте только синтетические файлы и отдельную пустую папку назначения.
4. Добавьте тесты. Для текстов интерфейса обновите оба JSON в `src/lllarge/locales` и обе версии инструкций в `docs/guide`. Для тестов JavaScript нужен Node.js.
5. Выполните проверки ниже. Если округлённое покрытие изменилось, добавьте обновлённый `assets/coverage.svg` в тот же коммит. CI сверяет его с измерением на Windows в Python 3.13.

```powershell
uv run --no-sync ruff check src tests scripts
uv run --no-sync coverage run --source=lllarge -m pytest -v
uv run --no-sync coverage report -m
uv run --no-sync python scripts/coverage_badge.py
uv run --no-sync zensical build --strict
uv run --no-sync python scripts/check_dependencies.py --offline
```

## Документация и сборка

Конфигурация сайта хранится в [mkdocs.yml](mkdocs.yml). Проект использует Zensical для просмотра и сборки. Локальный сервер запускается командой `uv run --no-sync zensical serve`.

GitHub Pages публикует [руководства](https://istoliarov.github.io/lllarge/) из каталога `docs/` в `master` через Jekyll. Главная страница и оба перевода используют те же исходники, что и Zensical. При изменении адресов проверьте ссылки в README, `docs/sitemap.xml` и языковые ссылки в `docs/_layouts/default.html`. Технические разделы и прототип исключены из публичного сайта в `docs/_config.yml`.

Для повторной проверки опубликованных страниц откройте в GitHub Actions **Check public guides → Run workflow** и выберите `master`. Проверка читает сайт без авторизации и сверяет доступность страниц, адреса в карте сайта и ссылки между переводами.

В Windows выполните `powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\build_windows.ps1`. Скрипт проверяет EXE на изолированных данных. Каталоги сборки и служебные файлы не входят в коммит.

В описании PR укажите проблему, поведение до и после изменений и выполненные проверки. Используйте Conventional Commits. Подробные правила приведены в [AGENTS.md](AGENTS.md). Изменения распространяются по [лицензии проекта](LICENSE).
