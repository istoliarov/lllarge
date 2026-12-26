"""Exercise both sides of the bootloader handoff without opening a window."""

import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from lllarge import cli
from scripts.package_windows import splash_script


def test_windows_bootloader_declares_dpi_awareness():
    scripts = Path(__file__).resolve().parents[1] / "scripts"
    root = ET.parse(scripts / "windows.manifest")
    settings = root.find(".//{urn:schemas-microsoft-com:asm.v3}windowsSettings")
    schema = "{http://schemas.microsoft.com/SMI/2016/WindowsSettings}"
    assert settings.findtext(schema + "dpiAwareness").split(",")[0] == "PerMonitorV2"
    assert settings.findtext(schema + "longPathAware") == "true"
    build = (scripts / "build_windows.ps1").read_text(encoding="utf-8")
    assert '--manifest "scripts\\windows.manifest"' in build


def _splash(dpi):
    # Run the packaged script with a virtual screen, clock, canvas and IPC caller.
    tcl = pytest.importorskip("tkinter").Tcl()
    tcl.setvar("dpi", dpi)
    tcl.eval("""
        package provide Tk 8.6
        proc winfo {kind args} {
            switch $kind {
                fpixels {return $::dpi}
                screenwidth {return 3840}
                screenheight {return 2160}
            }
        }
        proc frame args {}
        proc canvas {name args} {array set ::canvas $args}
        proc image args {}
        proc backdrop {cmd args} {
            if {$cmd eq "copy"} {set ::copy $args}
        }
        set ::now 0
        proc clock {kind} {return $::now}
        proc after {delay callback} {set ::delay $delay; set ::next $callback}
        proc .root.canvas {cmd args} {
            if {$cmd eq "coords"} {set ::right [lindex $args 3]}
            if {$cmd eq "create" && [lindex $args 0] eq "text"} {
                set options [lrange $args 3 end]
                lappend ::labels [dict get $options -text]
                lappend ::sizes [lindex [dict get $options -font] 1]
            }
        }
        proc update {kind} {set ::painted $::right}
        proc _ipc_caller {channel msg} {global status_text; set status_text $msg}
    """)
    script = splash_script(
        "{300 0 0 270} {250 270 0 225} {200 495 0 180} {225 0 270 202} "
        "{175 202 270 158} {150 360 270 135} {125 495 270 112} {100 607 270 90}"
    )
    assert script.isascii()
    tcl.eval(script)
    tcl.eval("proc startup::acknowledge {client} {set ::ack $client}")
    tcl.eval("_ipc_caller ipc unpacking")
    return tcl


@pytest.mark.parametrize(
    "dpi,width,height,title_px,logo_px",
    [
        (96, 540, 300, 30, 90),
        (120, 675, 375, 38, 112),
        (144, 810, 450, 45, 135),
        (167.96, 945, 525, 53, 158),
        (180, 1013, 563, 56, 180),
        (192, 1080, 600, 60, 180),
        (216, 1215, 675, 68, 202),
        (240, 1350, 750, 75, 225),
        (288, 1620, 900, 90, 270),
    ],
)
def test_splash_renders_at_device_resolution(dpi, width, height, title_px, logo_px):
    tcl = _splash(dpi)
    assert int(tcl.eval("set canvas(-width)")) == width
    assert int(tcl.eval("set canvas(-height)")) == height
    assert int(tcl.eval("set x_position")) == (3840 - width) // 2
    assert int(tcl.eval("set y_position")) == (2160 - height) // 2
    assert int(tcl.eval("expr {[lindex $copy 4] - [lindex $copy 2]}")) == logo_px
    assert int(tcl.eval("expr {[lindex $copy 5] - [lindex $copy 3]}")) == logo_px
    assert int(tcl.eval("lindex $sizes 0")) == -title_px
    assert tcl.eval("lindex $labels 2") == "Запуск приложения…"
    assert "· Безопасное копирование" in tcl.eval("lindex $labels 1")


@pytest.mark.parametrize("ready_ms", [16, 2496, 15008])
@pytest.mark.parametrize("dpi,left,right", [(96, 143, 397), (168, 250, 695)])
def test_boot_animation_paints_full_frame_before_reply(ready_ms, dpi, left, right):
    tcl = _splash(dpi)

    def step():
        tcl.eval("incr ::now $::delay; eval $::next")
        return float(tcl.eval("set ::right"))

    positions = [float(tcl.eval("set ::right"))]
    for _ in range(ready_ms // 16):
        positions.append(step())
    assert positions[0] == left
    assert left < positions[-1] <= left + (right - left) * 0.95
    tcl.eval("_ipc_caller ipc lllarge-ready")
    for _ in range(32):
        positions.append(step())
        if tcl.eval("set ::delay") == "120":
            break
    assert positions == sorted(positions)
    assert len(set(positions)) > 25
    assert float(tcl.eval("set ::painted")) == positions[-1] == right
    assert 180 <= int(tcl.eval("set ::now")) - ready_ms <= 496
    assert tcl.eval("info exists ::ack") == "0"
    assert tcl.eval("set ::delay") == "120"
    step()
    assert tcl.eval("set ::ack") == "ipc"


@pytest.mark.parametrize("timeout", [False, True])
def test_hidden_window_waits_for_full_bar_or_recovers_on_timeout(monkeypatch, timeout):
    events = []
    channel = Mock()
    channel.gettimeout.return_value = None

    def receive(size):
        assert size == 1
        channel.settimeout.assert_called_once_with(1.5)
        if timeout:
            events.append("timeout")
            raise TimeoutError
        events.append("full")
        return b"1"

    channel.recv.side_effect = receive
    splash = SimpleNamespace(
        is_alive=lambda: "close" not in events,
        close=lambda: events.append("close"),
        update_text=events.append,
        _ipc_socket=channel,
    )
    window = Mock()
    window.events.loaded.wait.side_effect = lambda timeout: events.append("loaded") or True
    window.events.closed.is_set.return_value = False
    window.show.side_effect = lambda: events.append("show")
    webview = SimpleNamespace(
        create_window=Mock(return_value=window),
        start=lambda worker, args, icon: worker(*args),
    )
    monkeypatch.setitem(sys.modules, "pyi_splash", splash)
    monkeypatch.setitem(sys.modules, "webview", webview)
    url = "http://127.0.0.1:18765"
    assert cli._run_native_window(url, SimpleNamespace())
    options = webview.create_window.call_args.kwargs
    assert options["hidden"] and options["url"] == url + "/#native-splash"
    assert events == ["loaded", "lllarge-ready", "timeout" if timeout else "full", "show", "close"]
    channel.settimeout.assert_called_with(None)


def test_source_launch_leaves_animation_to_web_ui(monkeypatch):
    webview = Mock()
    monkeypatch.setitem(sys.modules, "webview", webview)
    monkeypatch.setattr(cli, "_active_splash", lambda: None)
    url = "http://127.0.0.1:18765"
    assert cli._run_native_window(url, SimpleNamespace())
    options = webview.create_window.call_args.kwargs
    assert not options["hidden"] and options["url"] == url
    assert not webview.start.call_args.args
