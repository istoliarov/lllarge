"""Exercise file-backed translations offline, independent of the developer's OS."""

import asyncio
import json
import re
import shutil
import subprocess
from string import Formatter

import pytest
from fastapi.testclient import TestClient

from lllarge import i18n
from lllarge.backends.mock import MockFaultInjectionBackend
from lllarge.config import load_settings
from lllarge.errors import ServiceUnavailableError
from lllarge.platform.tray import _short_eta, _tray_text
from lllarge.web.app import STATIC_DIR, create_app


@pytest.mark.parametrize(
    ("system", "expected"),
    [
        ("ru_RU.UTF-8", "ru-RU"),
        ("RU-by", "ru-RU"),
        ("en_GB", "en-US"),
        ("fr-FR", "en-US"),
        ("", "en-US"),
    ],
)
def test_first_launch_detects_language_only_once(app_paths, monkeypatch, system, expected):
    monkeypatch.setattr(i18n, "_system_locale", lambda: system)
    assert load_settings(app_paths).language == expected
    assert json.loads(app_paths.settings_path.read_text("utf-8"))["language"] == expected
    monkeypatch.setattr(i18n, "_system_locale", lambda: pytest.fail("unexpected detection"))
    assert load_settings(app_paths).language == expected


@pytest.mark.parametrize("legacy", [{}, {"language": "../en-US"}, {"language": None}])
def test_language_migration_preserves_other_settings(app_paths, monkeypatch, legacy):
    app_paths.settings_path.write_text(
        json.dumps({"theme": "dark", "concurrency": 2, **legacy}), encoding="utf-8"
    )
    monkeypatch.setattr(i18n, "_system_locale", lambda: "en_US")
    settings = load_settings(app_paths)
    assert (settings.language, settings.theme, settings.concurrency) == ("en-US", "dark", 2)
    assert json.loads(app_paths.settings_path.read_text("utf-8"))["language"] == "en-US"


def test_catalogs_match_and_render_without_unresolved_keys():
    ru = i18n.catalog("ru-RU")
    en = i18n.catalog("en-US")
    assert ru.keys() == en.keys()
    for key in ru:
        assert ru[key].strip() and en[key].strip(), key
        assert not re.search("[А-Яа-яЁё]", en[key]), key
        fields = [
            [(name, spec) for _, name, spec, _ in Formatter().parse(text) if name is not None]
            for text in (ru[key], en[key])
        ]
        assert fields[0] == fields[1], key
    template = (STATIC_DIR / "index.html").read_text("utf-8")
    for language in i18n.LANGUAGES.values():
        page = i18n.render_ui(template, language)
        assert f'<html lang="{language}"' in page
        assert not re.search(r"\[\[(?:js:|markup:)?[\w.]+\]\]", page)
    with pytest.raises(ValueError):
        i18n.catalog("../en-US")


def test_translation_escaping_for_html_js_and_embedded_markup(monkeypatch):
    unsafe = "\"'\x60$\x7balert(1)}</script><b>&\n"
    monkeypatch.setitem(i18n.catalog("en-US"), "sample", unsafe)
    result = i18n.render_ui("[[sample]]|[[js:sample]]|[[markup:sample]]", "en-US")
    markup, js, nested = result.split("|")
    assert "<" not in result and "&lt;/script&gt;" in markup and "&quot;" in markup
    assert "&lt;/script&gt;" in nested
    assert all(char not in js + nested for char in ("'", "\x60", "$", "\n"))
    assert json.loads('"' + js + '"') == unsafe


def test_change_language_applies_to_view_errors_and_existing_journal(app_paths, monkeypatch):
    def client():
        app = create_app(
            paths=app_paths, backend=MockFaultInjectionBackend(), session_token="synthetic"
        )
        return TestClient(
            app, base_url="http://127.0.0.1", headers={"X-LLLarge-Token": "synthetic"}
        )

    with client() as browser:
        assert "</svg> Язык" in browser.get("/").text
        history = browser.get("/api/journal").json()["items"]
        assert history[-1]["message"] == "Приложение запущено в деморежиме"
        assert browser.get("/api/jobs/absent/items").json()["detail"] == "Задача не найдена"
        monkeypatch.setattr(i18n, "_system_locale", lambda: pytest.fail("unexpected detection"))
        assert browser.put("/api/settings", json={"language": "fr-FR"}).status_code == 422
        assert (
            browser.put("/api/settings", json={"language": "en-us"}).json()["language"] == "en-US"
        )
        assert browser.put("/api/settings", json={"theme": "dark"}).json()["language"] == "en-US"
        view = browser.get("/")
        assert 'for="set-language"' in view.text and "</svg> Language" in view.text
        assert ">Settings</span>" in view.text and "Настройки" not in view.text
        assert browser.get("/api/jobs/absent/items").json()["detail"] == "Task not found"
        translated = browser.get("/api/journal").json()["items"][-1]
        assert translated["timestamp"] == history[-1]["timestamp"]
        assert translated["message"] == "Application started in demo mode"

    with client() as browser:
        assert '<html lang="en-US"' in browser.get("/").text
        assert browser.put("/api/settings", json={"language": "ru-ru"}).json()["theme"] == "dark"
        assert "</svg> Язык" in browser.get("/").text


@pytest.mark.asyncio
async def test_worker_uses_live_choice_without_leaking_to_other_tasks():
    language = "ru-RU"
    ready = asyncio.Event()

    async def task():
        await ready.wait()
        return await asyncio.to_thread(_short_eta, 120)

    with i18n.use_language(lambda: language):
        transfer = asyncio.create_task(task())
        language = "en-US"
        assert _tray_text(None, {})[0] == "lllarge — no active transfers"
        assert (
            ServiceUnavailableError("503").user_message
            == "iCloud is temporarily unavailable (code 503)."
        )
    ready.set()
    assert await transfer == "≈ 2 min"
    assert _short_eta(120) == "≈ 2 мин"


def test_translate_only_known_saved_messages():
    name = "пример {0}.jpg"
    saved = i18n.tr("msg.recovery_failed", name)
    retry = i18n.tr("msg.after_attempts", i18n.tr("msg.network_error"), 4)
    with i18n.use_language("en-US"):
        assert i18n.localized_error(saved) == i18n.tr("msg.recovery_failed", name)
        assert i18n.localized_error(retry) == i18n.tr(
            "msg.after_attempts", i18n.tr("msg.network_error"), 4
        )
        assert i18n.localized_error(name) == name


def test_english_javascript_and_language_picker():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is needed to exercise browser handlers")
    html = i18n.render_ui((STATIC_DIR / "index.html").read_text("utf-8"), "en-US")
    script = html.split("<script>")[-1].split("</script>")[0]
    subprocess.run([node, "--check", "-"], input=script.encode(), check=True, timeout=10)
    test = """
        const assert = require("node:assert/strict");
        const state = {}, nodes = {}, writes = [];
        let reloads = 0, hash, fail = false;
        const document = {documentElement:{lang:"en-US"}};
        const history = {replaceState: (_, __, url) => { hash = url; }};
        const location = {reload: () => reloads++};
        const ui = id => nodes[id] ??= {
          reportValidity: () => true, addEventListener(name, cb) { this[name] = cb; }
        };
        function applyThemeAndScale() {}
        function toast() {}
        async function api(url, options) {
          if (fail) throw new Error("simulated write failure");
          writes.push([url, options]);
          return {...savedSettings, ...options.body};
        }
    """
    test += script[script.index("function fmtBytes(") : script.index("function escapeHtml(")]
    test += script[script.index("const jdPlurals") : script.index("function jdTitle(")]
    test += script[script.index("function formatTimeLeft(") : script.index("function jobTimeLeft(")]
    test += script[script.index("const preferences =") : script.index("// Diagnostics are built")]
    test += """
        assert.equal(jdFiles(1, true), "1 file");
        assert.equal(jdFiles(21), "21 files");
        assert.equal(formatTimeLeft(59), "less than a minute");
        assert.equal(formatTimeLeft(3720), "about 1 hour 2 minutes");
        assert.equal(fmtRate(1536), "1.5 KiB/s");
        (async () => {
          displaySettings({language:"en-US"});
          const picker = ui("set-language");
          assert.equal(picker.value, "en-US");
          fail = true;
          picker.value = "ru-RU";
          await picker.change();
          assert.equal(reloads, 0);
          assert.equal(picker.value, "en-US");
          assert.equal(picker.disabled, false);
          fail = false;
          picker.value = "ru-RU";
          await picker.change();
          assert.deepEqual(writes, [["/api/settings", {method:"PUT", body:{language:"ru-RU"}}]]);
          assert.equal(hash, "#settings");
          assert.equal(reloads, 1);
        })().catch(error => { console.error(error); process.exitCode = 1; });
    """
    subprocess.run([node, "-"], input=test.encode(), check=True, timeout=10)
