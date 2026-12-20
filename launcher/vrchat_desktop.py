#!/usr/bin/env python3
"""Normal, resizable desktop client for the independent VRChat user service."""
import json
from pathlib import Path
import sys

from PySide6.QtCore import QProcess, Qt, QTimer, QUrl, Slot
from PySide6.QtDBus import QDBusConnection, QDBusMessage
from PySide6.QtGui import QColor, QDesktopServices, QFont, QIcon, QPalette, QShortcut
from PySide6.QtWidgets import (QApplication, QBoxLayout, QButtonGroup, QCheckBox,
                               QComboBox, QMainWindow, QPlainTextEdit, QScrollArea,
                               QSizePolicy, QStackedWidget, QWidget)

import session_audio as audio
from session_state import STEPS, Session, clean
from desktop_style import (AMBER, BLUE, FG, MINT, MUTED, STYLE, Landscape, box,
                           button, card, icon, rule, symbol, text)

ROOT = Path(__file__).resolve().parent
APP_ID = audio.NAME
TITLE = "VRChat Session"


class Dashboard(QWidget):
    def __init__(self):
        super().__init__()
        self.setObjectName("page")
        layout = box(self, gap=16)
        self.hero = Landscape()
        hero = box(self.hero, pad=23, gap=7)
        self.headline = text("", "headline", True)
        self.detail = text("", "body", True)
        hero.addWidget(self.headline)
        hero.addWidget(self.detail)
        hero.addSpacing(5)
        actions = box(horizontal=True, gap=10)
        self.start = button("Start session", "primary", "play", "#092220")
        self.confirm = button("Start Envision", "primary", "done", "#092220")
        self.stop = button("End session", "end", "stop", "#ffb6ab")
        for control in (self.start, self.confirm, self.stop):
            actions.addWidget(control)
        actions.addStretch()
        hero.addLayout(actions)
        layout.addWidget(self.hero)
        self.notice = text("", "alert", True)
        layout.addWidget(self.notice)
        self.columns = box(horizontal=True, gap=16)
        layout.addLayout(self.columns, 10)
        startup, steps, header = card("Startup")
        self.progress = text("", "small")
        header.addWidget(self.progress)
        self.columns.addWidget(startup, 11)
        self.rows = {}
        self.restart = button("Restart WayVR", "small", "refresh", MINT)
        self.restart.setToolTip("Only the overlay started by this session can be restarted.")
        for i, (key, title, detail) in enumerate(STEPS):
            if i:
                steps.addWidget(rule())
            row = box(horizontal=True, gap=14)
            row.addWidget(symbol(key, "#a3bdcc", 22))
            labels = box(gap=3)
            labels.addStretch()
            labels.addWidget(text(title, "strong", True))
            info = text(detail, "small", True)
            labels.addWidget(info)
            labels.addStretch()
            row.addLayout(labels, 1)
            if key == "overlay":
                row.addWidget(self.restart)
            mark = symbol("idle", "#576477", 17)
            row.addWidget(mark)
            steps.addLayout(row, 1)
            self.rows[key] = (info, mark)
        right = box(gap=16)
        self.columns.addLayout(right, 10)
        pane, sound, header = card("Session audio", "audio")
        right.addWidget(pane, 1)
        self.auto = QCheckBox("Switch output on session start")
        self.auto.setCursor(Qt.PointingHandCursor)
        sound.addWidget(self.auto)
        choices = box(horizontal=True)
        self.outputs = QComboBox()
        self.outputs.setAccessibleName("Headset output")
        self.outputs.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.outputs.setMinimumContentsLength(8)
        self.outputs.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.refresh = button("", "refresh", "refresh", FG)
        self.refresh.setToolTip("Refresh audio outputs")
        self.refresh.setAccessibleName("Refresh audio outputs")
        choices.addWidget(self.outputs, 1)
        choices.addWidget(self.refresh)
        sound.addLayout(choices)
        self.current = text("Reading audio outputs…", "small", True)
        self.audio_note = text("", "small", True)
        sound.addWidget(self.current)
        sound.addWidget(self.audio_note)
        now = box(horizontal=True)
        self.switch = button("Switch now", "small")
        self.restore = button("Restore output", "small")
        now.addWidget(self.switch)
        now.addWidget(self.restore)
        now.addStretch()
        sound.addLayout(now)
        pane, tracking, header = card("Face tracking", "pulse")
        right.addWidget(pane, 1)
        self.channels = {}
        for key, title in (("eye", "Eyes"), ("face", "Mouth")):
            if key == "face":
                tracking.addWidget(rule())
            row = box(horizontal=True)
            row.addWidget(symbol("eye" if key == "eye" else "mouth", MUTED))
            row.addWidget(text(title, "strong"))
            value = text()
            row.addStretch()
            row.addWidget(value)
            tracking.addLayout(row)
            detail = text("", "small", True)
            tracking.addWidget(detail)
            self.channels[key] = (value, detail)
        foot = box(horizontal=True)
        foot.addWidget(symbol("info", MUTED, 15))
        foot.addWidget(text("Closing this window keeps your session running.", "small", True), 1)
        layout.addLayout(foot)
        layout.addStretch(1)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        width = self.width()
        self.columns.setDirection(QBoxLayout.TopToBottom if width < 735 else QBoxLayout.LeftToRight)
        label_width = int(width * .55) if width >= 500 else max(width - 48, 150)
        for label in (self.headline, self.detail):
            label.setMaximumWidth(label_width)

    def update_status(self, s, pending, problem, notice):
        idle = not s.active
        ready = not (problem or pending or s.phase in ("checking", "stopping"))
        running = ready and s.phase == "running"
        headline, detail = s.headline()
        if problem:
            headline, detail = "Service unavailable", problem
        elif pending == "start":
            headline, detail = "Preparing session", "Checking the launcher and SteamVR…"
        elif pending == "confirm":
            headline, detail = "Starting Envision", "Waiting for Monado to detect your devices…"
        elif pending == "stop":
            headline, detail = "Ending session", "Waiting for the session service to stop…"
        self.headline.setText(headline)
        self.detail.setText(detail)
        self.notice.setVisible(bool(notice))
        self.notice.setText(notice)
        self.start.setVisible(idle)
        self.start.setEnabled(ready)
        self.confirm.setVisible(s.phase == "confirm")
        self.confirm.setEnabled(ready and bool(s.id))
        self.stop.setVisible(s.active)
        self.stop.setText("End session" if s.phase == "running" else "Cancel" if s.phase != "stopping" else "Stopping…")
        self.stop.setEnabled(ready and bool(s.id))
        self.restart.setEnabled(running and s.overlay in ("running", "unavailable"))
        self.restart.setText("Starting…" if pending == "restart-wayvr" or s.overlay == "restarting"
                             else "Start WayVR" if s.overlay == "unavailable" and s.active else "Restart WayVR")
        self.switch.setVisible(s.phase == "running")
        self.switch.setEnabled(running and bool(self.outputs.currentData()))
        self.restore.setVisible(s.phase == "running" and s.restore)
        self.restore.setEnabled(running)
        self.progress.setText("In session" if s.phase == "running" else
                              f"Step {s.stage + 1} of {len(STEPS)}" if s.active and s.stage >= 0 and s.phase != "stopping" else "")
        for key, _, description in STEPS:
            detail, state = s.step(key, description)
            label, mark = self.rows[key]
            label.setText(detail)
            if mark.property("status") != state:
                mark.setProperty("status", state)
                color = {"idle": "#576477", "current": BLUE, "done": MINT, "error": AMBER}[state]
                mark.setPixmap(icon(state, color, 17))
                mark.setAccessibleName(state)
        for key, (value, info) in self.channels.items():
            report = s.tracking.get(key) or {}
            state = report.get("state", "waiting" if s.active else "standby")
            if problem:
                state = "unavailable"
            color = {"tracking": MINT, "standby": MUTED, "disabled": MUTED, "waiting": BLUE}.get(state, AMBER)
            value.setText(state.capitalize())
            value.setStyleSheet(f"color:{color};font-weight:550")
            standby = "Gaze and blinks" if key == "eye" else "Lip and jaw movement"
            info.setText(report.get("detail", "") or ("" if s.active else standby))
            info.setVisible(bool(info.text()))


class Diagnostics(QWidget):
    def __init__(self):
        super().__init__()
        layout = box(self, gap=14)
        self.actions = box(horizontal=True)
        layout.addLayout(self.actions)
        self.checks = {}
        for title, option in (("Run preflight", "--check"), ("Inspect devices", "--devices"), ("Bluetooth", "--bluetooth")):
            control = button(title)
            self.actions.addWidget(control)
            self.checks[option] = control
        self.actions.addStretch()
        self.result = text("Run a check or review the latest session output.", "small", True)
        layout.addWidget(self.result)
        self.console = QPlainTextEdit()
        self.console.setReadOnly(True)
        self.console.setPlaceholderText("Session logs and diagnostic results will appear here.")
        layout.addWidget(self.console, 1)
        footer = box(horizontal=True)
        self.open = button("Open log")
        self.copy = button("Copy output")
        footer.addWidget(self.open)
        footer.addWidget(self.copy)
        footer.addStretch()
        layout.addLayout(footer)
        self.copy.clicked.connect(lambda: QApplication.clipboard().setText(self.console.toPlainText()))
        self.history = ""
        self.last = None

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.actions.setDirection(QBoxLayout.TopToBottom if self.width() < 435 else QBoxLayout.LeftToRight)

    def update_log(self, s):
        self.open.setEnabled(bool(s.log))
        output = "\n\n".join(filter(None, (s.output, self.history)))
        self.copy.setEnabled(bool(output))
        if self.last == output:
            return
        self.last = output
        scroll = self.console.verticalScrollBar()
        value = scroll.value()
        bottom = value == scroll.maximum()
        self.console.setPlainText(output)
        scroll.setValue(scroll.maximum() if bottom else value)


class Window(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(TITLE)
        self.setWindowIcon(QIcon(icon("headset", MINT, 48)))
        self.resize(960, 820)
        self.session = Session()
        self.pending = self.problem = self.notice = ""
        self.audio_problem = ""
        self.jobs = {}
        self.devices = {}
        self.default = ""
        self.auto = False
        self.selection = ""
        try:
            self.auto, self.selection = audio.preferences()
        except (ValueError, OSError) as exc:
            self.notice = f"Could not read the audio settings. {exc}"

        container = QWidget()
        self.setCentralWidget(container)
        outer = box(container, horizontal=True, gap=0)
        outer.addStretch()
        page = QWidget()
        page.setMaximumWidth(1190)
        outer.addWidget(page, 1000)
        outer.addStretch()
        layout = box(page, gap=15, pad=21)
        bar = box(horizontal=True)
        layout.addLayout(bar)
        self.logo = symbol("headset", MINT, 31)
        self.brand = text("VRChat Session", "brand")
        bar.addWidget(self.logo)
        bar.addWidget(self.brand)
        bar.addStretch()
        self.tabs = QButtonGroup(self)
        self.stack = QStackedWidget()
        layout.addWidget(self.stack, 1)
        for i, name in enumerate(("Overview", "Diagnostics")):
            tab = button(name, "tab")
            tab.setCheckable(True)
            tab.setChecked(i == 0)
            self.tabs.addButton(tab, i)
            tab.clicked.connect(lambda checked, index=i: self.stack.setCurrentIndex(index))
            QShortcut(f"Ctrl+{i+1}", self, activated=tab.click)
            bar.addWidget(tab)
        self.panel = d = Dashboard()
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(d)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.stack.addWidget(scroll)
        self.diag = Diagnostics()
        self.stack.addWidget(self.diag)
        self.setMinimumSize(380, 365)
        for control, action in ((d.start, "start"), (d.stop, "stop"), (d.confirm, "confirm"),
                                (d.switch, "switch-audio"), (d.restore, "restore-audio"),
                                (d.restart, "restart-wayvr")):
            control.clicked.connect(lambda checked, act=action: self.command(act))
        d.auto.setChecked(self.auto)
        d.auto.clicked.connect(self.save_audio)
        d.outputs.activated.connect(self.save_audio)
        d.refresh.clicked.connect(self.read_audio)
        for option, control in self.diag.checks.items():
            control.clicked.connect(lambda checked, key=option: self.check(key))
        self.diag.open.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(self.session.log)))
        self.deadline = QTimer(self, singleShot=True)
        self.deadline.timeout.connect(self.expired)
        self.poll = QTimer(self)
        self.poll.timeout.connect(self.status)
        self.poll.start(2000)
        self.audio_poll = QTimer(self)
        self.audio_poll.timeout.connect(self.refresh_if_visible)
        self.audio_poll.start(8000)
        self.read_audio()
        self.render()
        self.status()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.brand.setVisible(self.width() >= 525)

    def launch(self, key, args, callback, timeout=9):
        """Keep subprocesses and the UI independent, with at most one probe per kind."""
        if key in self.jobs:
            return
        proc = QProcess(self)
        self.jobs[key] = proc

        def done(code, *_):
            if self.jobs.pop(key, None) is None:
                return
            stdout = bytes(proc.readAllStandardOutput()).decode(errors="replace")
            stderr = bytes(proc.readAllStandardError()).decode(errors="replace")
            proc.deleteLater()
            if code == 124:
                stderr = "The request timed out."
            callback(code, stdout, stderr.strip())

        proc.finished.connect(done)
        proc.errorOccurred.connect(lambda error: done(1) if error == QProcess.FailedToStart else None)
        proc.start("timeout", ["-k", "2", str(timeout), *map(str, args)])

    def status(self):
        if "command" not in self.jobs:
            self.launch("status", [ROOT / "vrchat-sessionctl", "status"], self.received)

    def received(self, code, output, error):
        if "command" in self.jobs:
            return
        old = self.session
        try:
            if code:
                raise ValueError(error or "Could not read the session service.")
            s = Session.parse(output)
        except ValueError as exc:
            self.problem = str(exc)
            self.render()
            return
        self.problem = ""
        if self.pending and s.acknowledged(old, self.pending):
            self.pending = ""
            self.deadline.stop()
        self.session = s
        if (s.audio, s.restore, s.active, s.handled) != (old.audio, old.restore, old.active, old.handled):
            self.read_audio()
        self.poll.setInterval(900 if s.active or self.pending else 2600)
        self.render()

    def command(self, action):
        if self.pending or self.problem:
            return
        # The service reads the saved sink name when the request arrives.
        if action == "switch-audio" and not self.save_audio():
            return
        self.pending = action
        self.notice = ""
        self.render()
        args = [ROOT / "vrchat-sessionctl", action]
        if action != "start":
            args.append(self.session.id)

        def finish(code, _, error):
            if code:
                self.notice = error or "The session service rejected this request."
                self.pending = ""
            else:
                self.deadline.start(18000)
            self.render()
            self.status()
        self.launch("command", args, finish)

    def expired(self):
        self.notice = "The service has not confirmed the last request. Check Diagnostics."
        self.pending = ""
        self.render()

    def check(self, option):
        if "diagnostic" in self.jobs:
            return
        label = self.diag.checks[option].text()
        self.diag.result.setText(label + "…")
        for control in self.diag.checks.values():
            control.setEnabled(False)
        self.render()

        def finish(code, output, error):
            for control in self.diag.checks.values():
                control.setEnabled(True)
            self.diag.result.setText(label + (" failed. See the output below." if code else " passed."))
            self.diag.history = (self.diag.history + f"\n── {label} ──\n" + clean(output + error) + "\n")[-32768:]
            self.render()
        self.launch("diagnostic", [ROOT / "start-vrchat.sh", option], finish, 24)

    def refresh_if_visible(self):
        if self.panel.isVisible() and not self.panel.outputs.view().isVisible() and not self.isMinimized():
            self.read_audio()

    def read_audio(self):
        self.panel.refresh.setEnabled(False)
        self.launch("audio", [sys.executable, ROOT / "session_audio.py", "list"], self.audio_received)

    def audio_received(self, code, output, error):
        d = self.panel
        d.refresh.setEnabled(True)
        if d.outputs.view().isVisible():
            return
        before = self.devices
        try:
            if code:
                raise ValueError(error or "Could not read output devices.")
            data = json.loads(output)
            self.devices, self.default = data["choices"], data["default"]
            self.audio_problem = ""
        except (ValueError, KeyError) as exc:
            self.devices, self.default = {}, ""
            self.audio_problem = str(exc)
        if self.devices != before or not d.outputs.count():
            d.outputs.clear()
            if self.selection and self.selection not in self.devices:
                d.outputs.addItem("Unavailable · " + self.selection, self.selection)
            for name, description in self.devices.items():
                d.outputs.addItem(description, name)
            d.outputs.setCurrentIndex(d.outputs.findData(self.selection))
        d.outputs.setPlaceholderText("Choose a headset output")
        d.outputs.setEnabled(bool(self.devices))
        self.render()

    def save_audio(self):
        checked, sink = self.panel.auto.isChecked(), self.panel.outputs.currentData() or ""
        try:
            if checked and sink not in self.devices:
                raise ValueError("Choose a connected output first.")
            audio.store(audio.CONFIG, {"auto": checked, "sink": sink})
            self.auto, self.selection = checked, sink
            self.notice = ""
        except (ValueError, OSError) as exc:
            self.panel.auto.setChecked(self.auto)
            self.panel.outputs.setCurrentIndex(self.panel.outputs.findData(self.selection))
            self.notice = str(exc)
            self.render()
            return False
        self.render()
        return True

    def render(self):
        d, s = self.panel, self.session
        d.update_status(s, self.pending, self.problem, self.notice)
        if "diagnostic" in self.jobs:
            d.start.setEnabled(False)
        self.diag.update_log(s)
        d.auto.setEnabled(self.auto or self.selection in self.devices)
        d.outputs.setToolTip(self.selection)
        d.switch.setEnabled(d.switch.isEnabled() and self.selection in self.devices)
        if self.default:
            d.current.setText("Current output  ·  " + self.devices.get(self.default, self.default))
        elif "audio" not in self.jobs:
            d.current.setText("No output detected")
        warning = self.audio_problem
        if self.selection and self.selection not in self.devices and "audio" not in self.jobs:
            warning = warning or "Saved output unavailable. Reconnect it or choose another output."
        if s.audio.startswith("warning "):
            warning = warning or s.audio[8:]
        d.audio_note.setStyleSheet("color:" + (AMBER if warning else MUTED))
        note = ("Restores the previous output when the session ends." if self.selection
                else "Choose an output to enable automatic switching.")
        d.audio_note.setText(warning or note)

    def closeEvent(self, event):
        self.poll.stop()
        self.audio_poll.stop()
        for proc in list(self.jobs.values()):
            proc.blockSignals(True)
            proc.terminate()
            if not proc.waitForFinished(350):
                proc.kill()
                proc.waitForFinished(350)
        super().closeEvent(event)


def application():
    app = QApplication(sys.argv)
    app.setApplicationName(APP_ID)
    app.setDesktopFileName(APP_ID)
    app.setApplicationDisplayName(TITLE)
    app.setStyle("Fusion")
    font = QFont()
    font.setFamilies(["Fira Sans", app.font().family(), "sans-serif"])
    app.setFont(font)
    palette = QPalette()
    for role, color in [(QPalette.Window, "#10141c"), (QPalette.Base, "#171e28"),
                        (QPalette.Text, FG), (QPalette.WindowText, FG), (QPalette.ButtonText, FG),
                        (QPalette.Button, "#26333c"), (QPalette.Highlight, "#317b71"),
                        (QPalette.HighlightedText, FG), (QPalette.PlaceholderText, MUTED)]:
        palette.setColor(role, QColor(color))
    app.setPalette(palette)
    app.setStyleSheet(STYLE)
    return app


if __name__ == "__main__":
    app = application()
    bus = QDBusConnection.sessionBus()
    name = "local.vrchat.SessionLinux"
    if bus.isConnected() and not bus.registerService(name):
        message = QDBusMessage.createMethodCall(name, "/", "local.vrchat.Session", "Show")
        bus.call(message)
        sys.exit(0)
    window = Window()
    if bus.isConnected():
        from PySide6.QtCore import ClassInfo, QObject

        @ClassInfo(**{"D-Bus Interface": "local.vrchat.Session"})
        class Activation(QObject):
            @Slot()
            def Show(self):
                if window.isMinimized():
                    window.showNormal()
                window.raise_()
                window.activateWindow()

        activation = Activation()
        bus.registerObject("/", activation, QDBusConnection.ExportAllSlots)
    window.show()
    sys.exit(app.exec())
