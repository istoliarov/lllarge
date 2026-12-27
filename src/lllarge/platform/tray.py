"""Windows notification icon, owned by pywebview's WinForms UI thread."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

logger = logging.getLogger("lllarge.tray")


class WindowsTray:
    def __init__(self, form: Any, state: Any, forms: Any, action: Any) -> None:
        self.form = form
        self.state = state
        self.forms = forms
        self.action = action
        self.icon = forms.NotifyIcon()
        self.menu = forms.ContextMenuStrip()
        try:
            self.icon.Icon = form.Icon
            if self.icon.Icon is None:
                raise RuntimeError("Missing window icon")
            self.icon.Text = "lllarge — iCloud Photos"
            self.menu.Items.Add("Открыть lllarge").Click += self.show
            self.quit = self.menu.Items.Add("Выйти из lllarge")
            self.quit.Click += self.exit
            self.icon.ContextMenuStrip = self.menu
            self.icon.MouseClick += self.clicked
            self.icon.BalloonTipClicked += self.show
            self.icon.Visible = True
            form.FormClosed += self.dispose
            form.FormClosing += self.closing
        except Exception:
            self.dispose()
            raise

    def dispose(self, *_: Any) -> None:
        self.icon.Visible = False
        self.icon.Dispose()
        self.menu.Dispose()

    def show(self, *_: Any) -> None:
        self.form.Show()
        if self.form.WindowState == self.forms.FormWindowState.Minimized:
            self.form.WindowState = self.forms.FormWindowState.Normal
        self.form.Activate()

    def clicked(self, sender: Any, event: Any) -> None:
        if event.Button == self.forms.MouseButtons.Left:
            self.show()

    def closing(self, sender: Any, event: Any) -> None:
        if self.state.ctx.restarting or event.CloseReason != self.forms.CloseReason.UserClosing:
            return
        event.Cancel = True
        self.form.Hide()
        self.icon.ShowBalloonTip(
            3500, "lllarge свёрнуто в трей",
            "Копирование продолжится в фоне. Нажмите на значок, чтобы открыть окно.",
            self.forms.ToolTipIcon.Info,
        )

    def exit(self, *_: Any) -> None:
        if self.quit.Enabled:
            self.quit.Enabled = False
            self._request(False)

    def _request(self, confirmed: bool) -> None:
        if confirmed:
            self.icon.Text = "lllarge — сохраняем прогресс…"
            self.icon.ShowBalloonTip(
                3500, "Подготовка к выходу", "Завершаем текущие файлы и сохраняем очередь.",
                self.forms.ToolTipIcon.Info,
            )

        async def check() -> None:
            result = await self.state.tray_exit(confirmed)
            if not self.form.IsDisposed:
                self.form.BeginInvoke(self.action(lambda: self._respond(result)))

        asyncio.run_coroutine_threadsafe(check(), self.state.loop)

    def _respond(self, result: str) -> None:
        f = self.forms
        if result == "closing":
            self.icon.Text = "lllarge — сохраняем прогресс…"
            return
        if result == "confirm":
            answer = f.MessageBox.Show(
                "Идёт копирование. Закрыть lllarge?\n\n"
                "Приложение завершит текущие файлы и поставит очередь на паузу. "
                "Продолжить можно после следующего запуска.",
                "Выход из lllarge", f.MessageBoxButtons.YesNo, f.MessageBoxIcon.Question,
                f.MessageBoxDefaultButton.Button2,
            )
            if answer == f.DialogResult.Yes:
                self._request(True)
                return
        elif result == "failed":
            f.MessageBox.Show("Не удалось сохранить очередь. Выход отменён.", "lllarge")
        else:
            f.MessageBox.Show("Дождитесь завершения текущей операции и повторите выход.", "lllarge")
        self.icon.Text = "lllarge — iCloud Photos"
        self.quit.Enabled = True


def attach(window: Any, state: Any) -> None:
    # before_show is synchronous on the Windows UI thread, after the CLR loads.
    def initialize() -> None:
        try:
            from System import Action
            from System.Windows import Forms

            window.tray = WindowsTray(window.native, state, Forms, Action)
        except Exception:
            # Never hide a window with no way to bring it back.
            logger.exception("Windows notification icon unavailable")

    window.events.before_show += initialize
