"""Windows notification icon, owned by pywebview's WinForms UI thread."""

from __future__ import annotations

import asyncio
import logging
from concurrent.futures import Future
from typing import Any

from lllarge.models import JobRecord

logger = logging.getLogger("lllarge.tray")


_IDLE = ("lllarge — нет активных передач", "Сейчас нет активных передач.")
_UNAVAILABLE = ("lllarge — iCloud Photos", "Приложение остаётся в трее.")


def _short_eta(seconds: float) -> str:
    if seconds < 60:
        return "< 1 мин"
    hours, minutes = divmod(int(seconds / 60 + 0.5), 60)
    if not hours:
        return f"≈ {minutes} мин"
    return f"≈ {hours} ч" + (f" {minutes} мин" if minutes else "")


def _tray_text(job: JobRecord | None, rt: dict[str, Any]) -> tuple[str, str]:
    """Return short hover text and a contextual message without file names."""
    if not job or job.status == "cancelled":
        return _IDLE
    total = max(0, job.total_items - job.skipped_items)
    if not total and job.skipped_items:
        return "lllarge — нет новых файлов", "Все файлы уже скопированы или пропущены."
    count = f"{job.completed_items} из {total}"
    if job.status == "paused_auth":
        return f"{count} · Нужен вход", "Для продолжения войдите в iCloud."
    if job.status == "paused":
        return f"{count} · Пауза", f"Копирование приостановлено. Передано {count}."
    if job.status == "completed":
        if job.failed_items:
            return f"{count} · Есть ошибки", f"Передано {count}. Проверьте ошибки в задаче."
        return f"{count} · Готово", f"Копирование завершено. Передано {count}."
    if job.status != "running":
        return _IDLE
    if rt.get("audit_phase"):
        message = ("Проверяем результат загрузки." if rt["audit_phase"] == "final"
                   else "Сверяем очередь с iCloud.")
        return f"{count} · Сверка", message
    if rt.get("network_state") == "offline":
        return f"{count} · Нет связи", "Ждём восстановления связи. Повторим автоматически."
    if rt.get("network_state") in ("server_wait", "recovering"):
        return f"{count} · Ждём iCloud", "Ждём ответа iCloud. Продолжим автоматически."
    files = rt.get("transfers", [])
    remaining = job.queued_bytes - sum(f["bytes_done"] for f in files)
    rate = rt.get("average_bps", 0)
    waiting = rt.get("awaiting_confirmation", 0)
    if remaining <= 0 or (not files and waiting and waiting >= job.queued_items):
        return f"{count} · Проверка", f"Передано {count}. Проверяем результат."
    operation = "Загрузка" if job.direction == "upload" else "Скачивание"
    unit = "файла" if total % 10 == 1 and total % 100 != 11 else "файлов"
    eta = f" · {_short_eta(remaining / rate)}" if rate > 0 else ""
    return f"{count} {unit}{eta}", f"{operation} продолжается в фоне. Передано {count}{eta}."


class WindowsTray:
    def __init__(self, form: Any, state: Any, forms: Any, action: Any) -> None:
        self.form = form
        self.state = state
        self.forms = forms
        self.action = action
        self.icon = forms.NotifyIcon()
        self.menu = forms.ContextMenuStrip()
        self.timer = forms.Timer()
        self._disposed = False
        self._pending: Future[None] | None = None
        self._notify = False
        self._previous: JobRecord | None = None
        try:
            self.icon.Icon = form.Icon
            if self.icon.Icon is None:
                raise RuntimeError("Missing window icon")
            self.icon.Text = _UNAVAILABLE[0]
            self.menu.Items.Add("Открыть lllarge").Click += self.show
            self.quit = self.menu.Items.Add("Выйти из lllarge")
            self.quit.Click += self.exit
            self.icon.ContextMenuStrip = self.menu
            self.icon.MouseClick += self.clicked
            self.icon.BalloonTipClicked += self.show
            self.icon.Visible = True
            form.FormClosed += self.dispose
            form.FormClosing += self.closing
            self.timer.Interval = 3000
            self.timer.Tick += self.refresh
            self.timer.Start()
            self.refresh()
        except Exception:
            self.dispose()
            raise

    def refresh(self, *_: Any) -> None:
        if self._disposed or self._pending is not None or not self.quit.Enabled:
            return
        loop = getattr(self.state, "loop", None)
        if loop is None or loop.is_closed():
            self._display(_UNAVAILABLE)
            return
        self._pending = asyncio.run_coroutine_threadsafe(self._read_progress(), loop)

    async def _read_progress(self) -> None:
        ctx = self.state.ctx
        try:
            job = await asyncio.to_thread(ctx.store.latest_transfer, self._previous)
            self._previous = job
            rt = ctx.engine.get_runtime_stats(job.id) if job and job.status == "running" else {}
            if (not job or job.status != "running") and ctx.engine.catalog_busy():
                text = ("lllarge — обновляем каталог", "Обновляем каталог iCloud в фоне.")
            else:
                text = _tray_text(job, rt)
        except Exception:
            logger.debug("Tray status unavailable", exc_info=True)
            text = _UNAVAILABLE
        if not self._disposed and not self.form.IsDisposed:
            try:
                self.form.BeginInvoke(self.action(lambda: self._display(text)))
            except Exception:
                # The native handle may have closed while the database was being read.
                self._pending = None
                logger.debug("Tray window unavailable", exc_info=True)

    def _display(self, text: tuple[str, str]) -> None:
        self._pending = None
        if self._disposed or not self.quit.Enabled:
            return
        tooltip, message = text
        # Keep the tooltip within the legacy WinForms NotifyIcon.Text limit.
        tooltip = tooltip[:63]
        if self.icon.Text != tooltip:
            self.icon.Text = tooltip
        if self._notify:
            self._notify = False
            self.icon.ShowBalloonTip(
                3500, "lllarge свёрнуто в трей", message, self.forms.ToolTipIcon.Info,
            )

    def dispose(self, *_: Any) -> None:
        self._disposed = True
        self.timer.Stop()
        self.timer.Dispose()
        if self._pending:
            self._pending.cancel()
        self.icon.Visible = False
        self.icon.Dispose()
        self.menu.Dispose()

    def show(self, *_: Any) -> None:
        self._notify = False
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
        self._notify = True
        self.refresh()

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
        self.quit.Enabled = True
        self.refresh()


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
