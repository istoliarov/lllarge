"""No desktop interaction. Simulate WinForms events on the application loop."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from lllarge.platform.tray import WindowsTray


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


async def test_exit_prompts_and_honors_both_answers():
    tray = make_tray()
    tray.state.loop = asyncio.get_running_loop()
    tray.state.tray_exit.side_effect = ["confirm", "confirm", "closing"]
    tray.form.IsDisposed = False
    tray.form.BeginInvoke.side_effect = lambda fn: fn()
    tray.forms.MessageBox.Show.side_effect = [
        tray.forms.DialogResult.No, tray.forms.DialogResult.Yes,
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
