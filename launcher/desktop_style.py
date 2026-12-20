"""Visual components for the Qt session window."""
from math import exp, sin
from pathlib import Path

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (QColor, QIcon, QLinearGradient, QPainter, QPainterPath,
                           QPen, QPixmap, QRadialGradient)
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

FG = "#ecf2f6"
MUTED = "#a0adbf"
MINT = "#70e5ca"
AMBER = "#ffbd86"
BLUE = "#8fc5ff"

STYLE = """
QMainWindow, QScrollArea, QWidget#page {background:#10141c; border:0}
QWidget {color:#ecf2f6; font-size:14px}
QLabel {background:transparent; border:none}
QLabel#brand {font-size:20px; font-weight:650}
QLabel#headline {font-size:28px; font-weight:700}
QLabel#heading {font-size:17px; font-weight:650}
QLabel#body {color:#c3d3de; font-size:14px}
QLabel#small {color:#a0adbf; font-size:13px}
QLabel#strong {font-size:14px; font-weight:600}
QLabel#alert {color:#ffbd86; font-size:13px}
QFrame#card {background:#191f2a; border:1px solid #2c3544; border-radius:14px}
QFrame#rule {background:#2c3544; max-height:1px; min-height:1px; border:0}
QPushButton, QComboBox {
    background:#232c3a; border:1px solid #354153; border-radius:8px;
    min-height:18px; padding:8px 12px; font-weight:550
}
QPushButton:hover, QComboBox:hover {background:#2c3949; border-color:#46566b}
QPushButton:pressed {background:#182029}
QPushButton:disabled, QComboBox:disabled {background:#1b222d; color:#8995a8; border-color:#313949}
QPushButton#tab {background:transparent; border:1px solid transparent; color:#a0adbf}
QPushButton#tab:hover {color:#ecf2f6; background:#1b232f}
QPushButton#tab:checked {color:#70e5ca; background:#1b3435}
QPushButton#primary, QPushButton#end {padding:10px 19px; font-size:15px; font-weight:650}
QPushButton#primary {background:#70e5ca; border-color:#70e5ca; color:#092220}
QPushButton#primary:hover {background:#95f5dc}
QPushButton#primary:pressed {background:#4fc7ab}
QPushButton#end {background:#3a282d; color:#ffb6ab; border-color:#694548}
QPushButton#end:hover {background:#513238}
QPushButton#primary:disabled, QPushButton#end:disabled {background:#354a50; color:#b0c1c6; border-color:#354a50}
QPushButton#small {font-size:13px; padding:6px 9px}
QPushButton#refresh {padding:8px}
QPushButton:focus, QPushButton#tab:focus, QComboBox:focus {border:1px solid #70e5ca}
QPushButton#primary:focus, QPushButton#end:focus {border:1px solid #ecf2f6}
QComboBox {background:#111821; font-weight:450; padding-left:10px; padding-right:21px}
QComboBox QAbstractItemView {background:#19202a; color:#ecf2f6; selection-background-color:#315651; selection-color:white; padding:4px; outline:none}
QCheckBox {spacing:10px; font-size:14px}
QCheckBox::indicator {width:17px; height:17px; border:1px solid #6f8397; border-radius:5px; background:#141c25}
QCheckBox::indicator:checked {background:#70e5ca; border:1px solid #70e5ca; image:url(":CHECK:")}
QCheckBox::indicator:hover, QCheckBox::indicator:focus {border:1px solid #70e5ca}
QCheckBox:disabled {color:#a0adbf}
QPlainTextEdit {background:#0c1118; color:#c8d8e6; border:1px solid #2c3544; padding:10px; border-radius:10px; font-size:13px; font-family:"Adwaita Mono", monospace}
QScrollBar:vertical {background:transparent; width:10px}
QScrollBar::handle:vertical {background:#3a4758; border-radius:4px; min-height:26px}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {height:0}
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {background:none}
QToolTip {color:#ecf2f6; background:#222d3a; border:1px solid #46566b; padding:4px}
""".replace(":CHECK:", str(Path(__file__).resolve().with_name("check.svg")))

PATHS = {
    "headset": "M3 7Q3 5 6 5H18Q21 5 21 7L22 16Q22 19 19 19H16L13 16Q12 15 11 16L8 19H5Q2 19 2 16Z M6 10H9 M15 10H18",
    "stations": "M7 3H17Q19 3 19 5V17H5V5Q5 3 7 3Z M9 21L11 17H13L15 21Z M9 9a3 3 0 1 0 6 0a3 3 0 1 0 -6 0",
    "confirm": "M4 10Q5 6 9 7L12 8L15 7Q19 6 20 10L22 17Q22 21 19 19L15 15H9L5 19Q2 21 2 17Z M7 11H10 M8.5 9.5V12.5 M15 12h.2 M17 10h.2",
    "monado": "M12 2L22 7L12 12L2 7Z M2 12L12 17L22 12 M2 17L12 22L22 17",
    "overlay": "M9 10V5Q9 4 10 4H21V14H16 M3 10H15V20H3Z",
    "face": "M3 8V5Q3 3 5 3H8 M16 3H19Q21 3 21 5V8 M21 16V19Q21 21 19 21H16 M8 21H5Q3 21 3 19V16 M8 9v1 M16 9v1 M8 14Q12 19 16 14",
    "game": "M5 4H19Q21 4 21 6V16Q21 18 19 18H9L4 22V18Q2 18 2 16V6Q2 4 5 4Z M7 11h.3 M11.5 11h.3 M16 11h.3",
    "play": "M6 4L20 12L6 20Z",
    "stop": "M5 5H19V19H5Z",
    "done": "M4 12L10 18L20 6",
    "idle": "M5 12a7 7 0 1 0 14 0a7 7 0 1 0 -14 0",
    "current": "M3 12a9 9 0 1 0 9 -9M12 7V12L16 14",
    "error": "M12 3L22 20H2Z M12 9V13 M12 16v.2",
    "refresh": "M20 5V10H15 M20 10A8.5 8.5 0 1 0 20 15",
    "eye": "M2 12Q12 -3 22 12Q12 27 2 12Z M9 12a3 3 0 1 0 6 0a3 3 0 1 0 -6 0",
    "mouth": "M2 12L8 8Q10 7 12 9Q14 7 16 8L22 12Q12 25 2 12Z M3 12Q12 14 21 12",
    "audio": "M3 14V12a9 9 0 0 1 18 0v2 M3 13H7V21H5Q3 21 3 19Z M21 13H17V21H19Q21 21 21 19Z",
    "pulse": "M2 12H7L10 4L14 20L17 12H22",
    "terminal": "M4 6L10 12L4 18 M12 18H20",
    "info": "M2 12a10 10 0 1 0 20 0a10 10 0 1 0 -20 0 M12 11V16 M12 7v.3",
}


def icon(key, color=MUTED, size=20):
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
           f'<path d="{PATHS[key]}" fill="none" stroke="{color}" stroke-width="1.85" '
           'stroke-linecap="round" stroke-linejoin="round"/></svg>')
    pix = QPixmap(size * 2, size * 2)
    pix.fill(Qt.transparent)
    painter = QPainter(pix)
    QSvgRenderer(svg.encode()).render(painter)
    painter.end()
    pix.setDevicePixelRatio(2)
    return pix


def symbol(key, color=MUTED, size=20):
    label = QLabel()
    label.setPixmap(icon(key, color, size))
    return label


def text(value="", role="", wrap=False):
    label = QLabel(value)
    label.setTextFormat(Qt.PlainText)
    label.setObjectName(role)
    label.setWordWrap(wrap)
    return label


def button(value, role="", glyph=None, color=MUTED):
    result = QPushButton(value)
    result.setObjectName(role)
    result.setCursor(Qt.PointingHandCursor)
    if glyph:
        result.setIcon(QIcon(icon(glyph, color)))
    return result


def box(parent=None, horizontal=False, gap=8, pad=0):
    layout = (QHBoxLayout if horizontal else QVBoxLayout)(parent)
    layout.setContentsMargins(pad, pad, pad, pad)
    layout.setSpacing(gap)
    return layout


def card(title, glyph=None):
    pane = QFrame()
    pane.setObjectName("card")
    layout = box(pane, gap=12, pad=19)
    head = box(horizontal=True)
    if glyph:
        head.addWidget(symbol(glyph, MINT, 19))
    head.addWidget(text(title, "heading"))
    head.addStretch()
    layout.addLayout(head)
    return pane, layout, head


def rule():
    line = QFrame()
    line.setObjectName("rule")
    return line


class Landscape(QWidget):
    """A wireframe horizon behind the session controls, scaled to the tile."""
    def paintEvent(self, event):
        w, h = self.width(), self.height()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        clip = QPainterPath()
        clip.addRoundedRect(QRectF(0, 0, w, h), 15, 15)
        p.setClipPath(clip)
        sky = QLinearGradient(0, 0, w, h)
        sky.setColorAt(0, QColor("#192e39"))
        sky.setColorAt(.42, QColor("#192e39"))
        sky.setColorAt(1, QColor("#132234"))
        p.fillPath(clip, sky)
        if w < 500:
            return
        p.translate(w, h)
        p.scale(min(w / 860, 1.4), h / 176)
        p.setClipRect(QRectF(-520, -176, 520, 176), Qt.IntersectClip)
        center = QPointF(-155, -93)
        glow = QRadialGradient(center, 168)
        glow.setColorAt(0, QColor(96, 235, 201, 88))
        glow.setColorAt(1, QColor(43, 189, 193, 0))
        p.fillRect(QRectF(-350, -176, 350, 176), glow)
        p.setPen(QPen(QColor(192, 242, 240, 150), 1.4))
        for i in range(38):
            p.drawPoint(QPointF(-((i * 193) % 372), -168 + (i * 137) % 89))
        p.setPen(Qt.NoPen)
        moon = QLinearGradient(0, -135, 0, -51)
        moon.setColorAt(0, QColor("#a2f5db"))
        moon.setColorAt(1, QColor("#399ea9"))
        p.setBrush(moon)
        p.drawEllipse(center, min(39, 39 * h / 176 * 860 / w), min(39, 39 * w / 860 * 176 / h))
        for k in range(3):
            ridge = QPainterPath()
            for x in range(-530, 5, 3):
                y = (-84 + 24 * k + sin(x / 33 + 2.4 * k) * 13 + sin(x / 12 + k) * 4
                     - 34 * exp(-((x + 54 + k * 22) / 39) ** 2))
                if x == -530:
                    ridge.moveTo(x, y)
                else:
                    ridge.lineTo(x, y)
            p.setPen(QPen(QColor("#489693"), 0.8))
            p.drawPath(ridge)
            ridge.lineTo(5, 1)
            ridge.lineTo(-530, 1)
            p.fillPath(ridge, QColor(("#255461", "#1a4251", "#142f41")[k]))
        p.setPen(QPen(QColor(87, 206, 191, 95), 0.85))
        for i in range(10):
            p.drawLine(QPointF(-490, -35 + i * i * .43), QPointF(0, -35 + i * i * .43))
        for j in range(-20, 12):
            p.drawLine(QPointF(-155 + j * 12, -35), QPointF(-155 + j * 44, 2))
        fade = QLinearGradient(-530, 0, -205, 0)
        fade.setColorAt(0, QColor("#192e39"))
        fade.setColorAt(1, QColor(25, 46, 57, 0))
        p.fillRect(QRectF(-540, -180, 550, 185), fade)
