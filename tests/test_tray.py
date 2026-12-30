"""No desktop interaction. Simulate WinForms events on the application loop."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from lllarge.i18n import use_language
from lllarge.models import JobRecord
from lllarge.platform.tray import WindowsTray, _tray_text


def make_tray():
    form, forms = MagicMock(), MagicMock()
    state = SimpleNamespace(ctx=SimpleNamespace(restarting=False), tray_exit=AsyncMock())
    tray = WindowsTray(form, state, forms, lambda fn: fn)
    tray.quit.Enabled = True
    return tray


def test_close_hides_and_left_click_restores_unless_exiting():
    tray = make_tray()
    event = SimpleNamespace(Cancel=False, CloseReason=tray.forms.CloseReason.UserClosing)
    tray.closing(None, event)
    assert event.Cancel
    tray.form.Hide.assert_called_once()
    tray.icon.ShowBalloonTip.assert_called_once()
    tray.state.tray_exit.assert_not_called()
    tray.clicked(None, SimpleNamespace(Button=tray.forms.MouseButtons.Left))
    tray.form.Show.assert_called_once()
    tray.form.Activate.assert_called_once()
    tray.state.ctx.restarting = True
    event.Cancel = False
    tray.closing(None, event)
    assert not event.Cancel
    tray.dispose()
    tray.icon.Dispose.assert_called_once()


def test_tray_refresh_follows_the_settings_language():
    tray = make_tray()
    tray.state.ctx.settings = SimpleNamespace(language="en-US")
    tray.refresh()
    assert tray.quit.Text == "Quit lllarge"
    tray.state.ctx.settings.language = "ru-RU"
    tray.refresh()
    assert tray.quit.Text == "Выйти из lllarge"
    tray.dispose()


def test_progress_text_matches_the_task_card_without_paths():
    job = JobRecord(
        id="j",
        direction="upload",
        service="mock",
        source_root="private",
        target_root="secret",
        created_at="a",
        updated_at="b",
        status="running",
        completed_items=2534,
        total_items=8897,
        skipped_items=10,
        queued_items=6353,
        queued_bytes=361420,
    )
    rt = {"average_bps": 1, "transfers": [{"bytes_done": 100, "filename": "private"}]}
    tip, notice = _tray_text(job, rt)
    assert tip == "2534 из 8887 файлов · ≈ 100 ч 22 мин"
    assert "Загрузка" in notice and "private" not in notice
    with use_language("en-US"):
        small_job = job.model_copy(
            update={
                "total_items": 21,
                "skipped_items": 0,
                "completed_items": 1,
                "queued_items": 20,
            }
        )
        tip, notice = _tray_text(small_job, rt)
        assert tip == "1 of 21 files · ≈ 100 h 22 min"
        assert "Upload" in notice and "private" not in notice
    assert _tray_text(job, {})[0] == "2534 из 8887 файлов"
    job.direction = "download"
    job.queued_bytes = 159
    assert _tray_text(job, rt)[0].endswith(" · < 1 мин")
    assert "Скачивание" in _tray_text(job, rt)[1]
    job.queued_bytes = 220
    assert _tray_text(job, rt)[0].endswith(" · ≈ 2 мин")
    for key, value, label in [
        ("audit_phase", "final", "Сверка"),
        ("network_state", "offline", "Нет связи"),
        ("network_state", "server_wait", "Ждём iCloud"),
        ("network_state", "recovering", "Ждём iCloud"),
    ]:
        tip, _ = _tray_text(job, {**rt, key: value})
        assert tip.endswith(label) and "мин" not in tip
    assert "Проверка" in _tray_text(job, {"awaiting_confirmation": job.queued_items})[0]
    for status, label in [
        ("paused", "Пауза"),
        ("paused_auth", "Нужен вход"),
        ("completed", "Готово"),
        ("cancelled", "нет активных передач"),
    ]:
        job.status = status
        tip, notice = _tray_text(job, rt)
        assert label in tip and "мин" not in tip and "продолжается" not in notice
    job.status = "completed"
    job.failed_items = 1
    assert "ошибки" in _tray_text(job, rt)[0]


async def test_tray_updates_in_background_only_notifies_on_hide(store):
    tray = make_tray()
    tray.state.loop = asyncio.get_running_loop()
    tray.state.ctx.store = store
    tray.state.ctx.engine = SimpleNamespace(
        get_runtime_stats=lambda _: {"average_bps": 1},
        catalog_busy=lambda: False,
    )
    tray.form.IsDisposed = False
    tray.form.BeginInvoke.side_effect = lambda fn: fn()
    event = SimpleNamespace(Cancel=False, CloseReason=tray.forms.CloseReason.UserClosing)

    async def wait_for_update():
        async with asyncio.timeout(3):
            while tray._pending is not None:
                await asyncio.sleep(0.001)

    tray.closing(None, event)
    await wait_for_update()
    assert "нет активных передач" in tray.icon.ShowBalloonTip.call_args.args[2]
    tray.show()
    job = store.create_job(
        direction="upload", service="mock", source_root="p", target_root="t", status="running"
    )
    store.add_items_bulk(
        [
            {"job_id": job.id, "primary_path": str(i), "filename": str(i), "total_size_bytes": 60}
            for i in range(2)
        ]
    )
    # A newer paused task must not obscure the active one.
    store.create_job(
        direction="upload", service="mock", source_root="p", target_root="t", status="paused"
    )
    tray.refresh()
    tray.closing(None, event)
    await wait_for_update()
    assert tray.icon.Text == "0 из 2 файлов · ≈ 2 мин"
    assert "Загрузка" in tray.icon.ShowBalloonTip.call_args.args[2]
    store.update_item_status(store.get_next_runnable_item(job.id).id, "completed")
    tray.refresh()
    await wait_for_update()
    assert tray.icon.Text == "1 из 2 файлов · ≈ 1 мин"
    assert tray.icon.ShowBalloonTip.call_count == 2
    store.update_job_status(job.id, "paused")
    tray.closing(None, event)
    await wait_for_update()
    assert "Пауза" in tray.icon.Text and "мин" not in tray.icon.Text
    assert "приостановлено" in tray.icon.ShowBalloonTip.call_args.args[2]
    tray.refresh()
    tray.dispose()
    tray.timer.Stop.assert_called_once()
    tray.timer.Dispose.assert_called_once()
    tray._display(("late", "late"))
    assert "late" not in tray.icon.Text


async def test_exit_prompts_and_honors_both_answers():
    tray = make_tray()
    tray.state.loop = asyncio.get_running_loop()
    tray.state.tray_exit.side_effect = ["confirm", "confirm", "closing"]
    tray.form.IsDisposed = False
    tray.form.BeginInvoke.side_effect = lambda fn: fn()
    tray.forms.MessageBox.Show.side_effect = [
        tray.forms.DialogResult.No,
        tray.forms.DialogResult.Yes,
    ]
    async with asyncio.timeout(3):
        tray.exit()
        while not tray.quit.Enabled:
            await asyncio.sleep(0)
        tray.state.tray_exit.assert_awaited_once_with(False)
        tray.exit()
        while tray.state.tray_exit.await_count < 3:
            await asyncio.sleep(0)
        tray.state.tray_exit.assert_awaited_with(True)
        assert tray.forms.MessageBox.Show.call_count == 2
