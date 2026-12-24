"""Boardline desktop client: Qt6 window driving an Android chess board.

Layout of this module:

    make_reader / side_name / box_moved   small shared helpers
    BoardView                             phone-screen widget (paint + input)
    Window                                application window and tracking loop
    main                                  argument parsing and test entry

Behavioural invariants kept from the field-tested version:

- send() never recalibrates; it verifies geometry with recalibrate=False and
  turns a mismatch into the stale-match flow ("Board changed. Press Find
  board or Set FEN.") instead of tapping somewhere random.
- Mirror clicks outside the calibrated board are ignored unless the user
  opts in with the Whole screen checkbox.
- Set FEN restores tracking from any position and keeps Control phone on.
"""

import argparse
import inspect
import math
import os
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor

import chess
import chess.engine
import numpy as np
from PyQt6.QtCore import Qt, QTimer, QRect, QPointF, pyqtSignal
from PyQt6.QtGui import QColor, QImage, QPainter, QPen, QPolygonF, QShortcut
from PyQt6.QtWidgets import (QApplication, QCheckBox, QComboBox, QDoubleSpinBox, QHBoxLayout,
                             QInputDialog, QLabel, QPlainTextEdit, QPushButton, QSplitter,
                             QVBoxLayout, QWidget)

from board import Reader, detect_board, detect_side, position
from game import Demo, Match
from mirror import connect
from players import MODEL, choose

#: Seconds between automatic geometry checks of the live frame.
GEOMETRY_INTERVAL = 1.5
#: Pixel drift of the board box that counts as "the board moved".
BOX_TOLERANCE = 5


def make_reader(image, box, white=None, board=None):
    """Build a Reader labelled with a known position when one is available."""
    if board is None:
        return Reader(image, box, white)
    if 'board' in inspect.signature(Reader).parameters:
        return Reader(image, box, white, board=board)
    reader = Reader(image, box, white)
    reader.opening = board.copy(stack=False)
    reader.labels = position(board)
    reader.start_board = board.copy(stack=False)
    return reader


def side_name(white):
    """Human-readable colour name for status messages."""
    return 'White' if white else 'Black'


def box_moved(old, new, tolerance=BOX_TOLERANCE):
    """True when the detected board box drifted beyond the tolerance."""
    return any(abs(int(a) - int(b)) > tolerance for a, b in zip(old, new))


class BoardView(QWidget):
    """Shows the phone frame and turns mouse input into taps or a drag box.

    With Control phone active every drag of the mouse injects touch events
    (confined to the calibrated board unless Whole screen is set); without
    it, a drag draws the calibration rectangle.
    """

    selected = pyqtSignal(tuple)
    pointer = pyqtSignal(int, tuple, tuple)
    outside = pyqtSignal(tuple)

    def __init__(self):
        super().__init__()
        self.setMinimumSize(300, 340)
        self.frame = self.raw = self.match = self.anchor = None
        self.view = QRect()
        self.control = False
        self.whole = False
        self.pressed = None

    def show_frame(self, image, match):
        """Display a new device frame (skipping rebuilds of the same one)."""
        self.match = match
        if image is not self.raw:
            self.raw = image
            self.frame = (QImage(image.tobytes(), *image.size, image.width*3,
                                 QImage.Format.Format_RGB888).copy() if image else None)
        self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor('#0b0d10'))
        if not self.frame:
            return
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        self.view.setSize(self.frame.size().scaled(self.size(), Qt.AspectRatioMode.KeepAspectRatio))
        self.view.moveCenter(self.rect().center())
        p.drawImage(self.view, self.frame)
        teal = QColor('#2dd4bf')
        p.setPen(QPen(teal, 2))
        if self.anchor is not None:
            p.drawRect(QRect(self.anchor, self.cursor_pos).normalized())
        if not self.match:
            return

        def point(x, y):
            return QPointF(self.view.x()+x*self.view.width()/self.raw.width,
                           self.view.y()+y*self.view.height()/self.raw.height)

        reader = self.match.reader
        x, y, r, b = reader.box
        p.drawRect(QRect(point(x, y).toPoint(), point(r, b).toPoint()).adjusted(1, 1, -2, -2))
        move = self.match.suggestion
        if self.match.ready and move:
            a, z = [point(*reader.points[i]) for i in (move.from_square, move.to_square)]
            length = math.hypot(z.x()-a.x(), z.y()-a.y())
            d = (z-a)*(min(21, length*.4)/length)
            wing = QPointF(-d.y(), d.x())*.55
            p.setPen(QPen(teal, 5))
            p.drawLine(a, z-d*.7)
            p.setBrush(teal)
            p.drawPolygon(QPolygonF([z, z-d+wing, z-d-wing]))

    def phone_point(self, pos):
        """Map a widget position to a device-screen pixel."""
        return tuple(max(0, min(n-1, int((v-start)*n/span))) for v, start, n, span in (
            (pos.x(), self.view.x(), self.raw.width, self.view.width()),
            (pos.y(), self.view.y(), self.raw.height, self.view.height())))

    def mousePressEvent(self, event):
        pos = event.position().toPoint()
        if event.button() != Qt.MouseButton.LeftButton or not self.raw or not self.view.contains(pos):
            return
        if self.control:
            point = self.phone_point(pos)
            if self.match and not self.whole:
                x, y, right, bottom = self.match.reader.box
                if not (x <= point[0] <= right and y <= point[1] <= bottom):
                    self.outside.emit(point)
                    return
            self.pressed = self.raw.size
            self.pointer.emit(0, point, self.pressed)
        elif not self.match:
            self.anchor = self.cursor_pos = pos

    def mouseMoveEvent(self, event):
        self.cursor_pos = event.position().toPoint()
        if self.pressed and self.raw:
            self.pointer.emit(2, self.phone_point(self.cursor_pos), self.pressed)
        self.update()

    def mouseReleaseEvent(self, event):
        pos = event.position().toPoint()
        if self.pressed:
            if self.raw:
                self.pointer.emit(1, self.phone_point(pos), self.pressed)
            self.pressed = None
            return
        if self.anchor is None or not self.raw:
            return
        box = QRect(self.anchor, pos).normalized().intersected(self.view)
        self.anchor = None
        dx, dy = self.raw.width/self.view.width(), self.raw.height/self.view.height()
        self.selected.emit((round((box.left()-self.view.x())*dx), round((box.top()-self.view.y())*dy),
                            round((box.right()+1-self.view.x())*dx), round((box.bottom()+1-self.view.y())*dy)))


class Window(QWidget):
    """Main window: connection, calibration, tracking loop and move play."""

    output = pyqtSignal(str)

    def __init__(self, engine, pool, args):
        super().__init__()
        self.engine, self.pool = engine, pool
        self.white = args.side == 'white'
        self.device = self.session = self.match = self.job = None
        self.revision = 0
        self.failed = self.detect = False
        self.stale = False
        self.last_status = ''
        self.last_box = self.history_match = None
        self.last_outside = self.next_check = 0.0
        self.last_seq = -1
        self.last_paint = 0.0
        self.last_observe = 0.0
        self.start_fen = getattr(args, 'fen', None)
        self.fen_applied = not bool(self.start_fen)
        self.setWindowTitle('Boardline / Chess practice')
        self.resize(1140, 790)
        self.setStyleSheet("""
            QWidget { background:#101318; color:#e9edf3; font:14px sans-serif; }
            QComboBox, QPushButton, QDoubleSpinBox { background:#191e26; border:1px solid #323945;
                border-radius:6px; padding:8px; }
            QPushButton:hover { border-color:#2dd4bf; }
            QPushButton:checked, #play { background:#2dd4bf; color:#052420; }
            QPushButton:disabled { color:#85909f; background:#191e26; }
            #title { font-size:25px; font-weight:600; }
            #move { font-size:23px; color:#50dfca; }
            QPlainTextEdit { background:#0b0d10; font:13px monospace; border:1px solid #292f39; padding:8px; }
        """)
        self._build_ui(args)
        self.mode.currentIndexChanged.connect(self.invalidate)
        self.model.currentTextChanged.connect(self.invalidate)
        self.seconds.valueChanged.connect(self.invalidate)
        self.view.selected.connect(self.calibrate)
        self.view.pointer.connect(self.forward_touch)
        self.view.outside.connect(self.outside_touch)
        QShortcut('Esc', self, activated=self.close)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.tick)
        self.timer.start(100)
        self.invalidate()
        if args.demo:
            self.reset()
        else:
            self.toggle_device()

    def _build_ui(self, args):
        """Create the splitter, board view and the control panel."""
        outer = QHBoxLayout(self)
        split = QSplitter()
        outer.addWidget(split)
        self.view = BoardView()
        split.addWidget(self.view)
        panel = QWidget()
        panel.setMinimumWidth(400)
        split.addWidget(panel)
        split.setSizes([650, 450])
        split.setChildrenCollapsible(False)
        col = QVBoxLayout(panel)
        col.setSpacing(12)

        def row(*widgets):
            line = QHBoxLayout()
            for widget in widgets:
                line.addWidget(widget)
            col.addLayout(line)

        def button(text, action, key=None):
            widget = QPushButton(text)
            widget.clicked.connect(action)
            if key:
                QShortcut(key, self, activated=widget.click)
                widget.setToolTip(key)
            return widget

        title = QLabel('Boardline')
        title.setObjectName('title')
        self.source = QLabel()
        row(title, self.source)
        self.link = button('Connect Android', self.toggle_device)
        self.flip = button('Flip side', self.switch_side, 'F')
        self.fen_button = button('Set FEN', lambda: self.set_fen())
        row(self.link, self.flip, self.fen_button, button('Reset', self.reset, 'R'),
            button('Find board', self.find, 'D'))
        self.control = QCheckBox('Control phone')
        self.control.toggled.connect(self.set_control)
        self.whole = QCheckBox('Whole screen')
        self.whole.setToolTip('Allow mirror clicks outside the calibrated board')
        self.whole.toggled.connect(self.set_whole)
        self.gesture = QComboBox()
        self.gesture.addItems(['Tap twice', 'Drag'])
        row(self.control, self.whole, QLabel('Move input'), self.gesture)
        self.mode = QComboBox()
        self.mode.addItems(['Stockfish', 'AI'])
        self.mode.setCurrentIndex(int(args.mode == 'ai'))
        self.seconds = QDoubleSpinBox()
        self.seconds.setRange(.02, 10)
        self.seconds.setSingleStep(.1)
        self.seconds.setSuffix(' s')
        self.seconds.setValue(args.time)
        self.model = QComboBox()
        self.model.addItems(list(dict.fromkeys([args.model, MODEL])))
        row(QLabel('Mode'), self.mode, self.seconds, self.model)
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.move = QLabel()
        self.move.setObjectName('move')
        col.addWidget(self.status)
        col.addWidget(self.move)
        self.play = button('Play move', self.send, 'Space')
        self.play.setObjectName('play')
        self.auto = button('Autoplay', self.toggle_auto, 'A')
        self.auto.setCheckable(True)
        row(self.play, self.auto, button('Analyze again', self.invalidate))
        self.history = QLabel('Moves')
        self.history.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.history.setWordWrap(True)
        self.history.setMaximumHeight(64)
        col.addWidget(self.history)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMinimumHeight(125)
        self.output.connect(self.append)
        row(QLabel('Session output'), button('Copy output', self.copy_log))
        col.addWidget(self.log, 1)

    # ------------------------------------------------------------- output

    def append(self, text):
        """Add a timestamped line to the session log, autoscrolling."""
        bar = self.log.verticalScrollBar()
        follow = bar.value() == bar.maximum()
        self.log.appendPlainText(time.strftime('%H:%M:%S  ') + text)
        if follow:
            bar.setValue(bar.maximum())

    def copy_log(self):
        QApplication.clipboard().setText(self.log.toPlainText())

    def report(self, text):
        """Show text in the status label and log it when it changes."""
        self.status.setText(text)
        if text != self.last_status:
            self.append(text)
            self.last_status = text

    def pause_analysis(self):
        """Stop any pending suggestion; used before recalibration and edits."""
        self.revision += 1
        self.failed = False
        self.auto.setChecked(False)
        self.play.setEnabled(False)
        if self.match:
            self.match.suggestion = None
            self.match.auto = False

    def invalidate(self):
        """React to a mode/model/time change by pausing the analysis."""
        self.pause_analysis()
        ai = self.mode.currentIndex() == 1
        self.seconds.setVisible(not ai)
        self.model.setVisible(ai)
        self.append('AI / OpenCode CLI: FEN and legal moves' if ai else 'Local Stockfish mode')

    # ----------------------------------------------------------- geometry

    def check_geometry(self, image, recalibrate=True):
        """Verify the live frame still matches the calibrated board.

        Returns True when the board box and side are unchanged.  On a change
        the analysis is paused; with recalibrate the existing reader is
        re-pointed at the new geometry, otherwise the match goes stale and
        the user is asked to Find board or Set FEN.
        """
        m = self.match
        if not (self.session and image and m):
            return True
        try:
            box = detect_board(image)
            white = detect_side(image, box)
        except ValueError as e:
            self.mark_stale(m, f'Board not visible ({e}). Press Find board or Set FEN.')
            return False
        if not box_moved(m.reader.box, box) and white == m.reader.white:
            self.stale = False
            return True
        self.pause_analysis()
        m.pending = m.candidate = None
        m.ready = False
        self.view.pressed = None
        if recalibrate:
            reader = m.reader
            reader.box = box
            reader.size = image.size
            if reader.white != white:
                reader.white = white
                reader.order = np.arange(64) ^ (56 if white else 7)
            x, y, right, bottom = box
            w, h = right - x, bottom - y
            reader.points = [(round(x + (i % 8 + .5) * w / 8),
                              round(y + (i // 8 + .5) * h / 8)) for i in reader.order]
            m.white = white
            m.changed = time.monotonic()
            m.status = 'Checking position'
            m.candidate = None
            m.failed_seen = None
            self.white = white
            self.flip.setText('White bottom' if white else 'Black bottom')
            self.last_box = box
            self.stale = False
            self.append(f'Board moved to {box}; recalibrated {side_name(white)} bottom.')
            return True
        self.mark_stale(m, 'Board changed. Press Find board or Set FEN.')
        return False

    def mark_stale(self, match, message):
        """Park the match until the user recalibrates or sets a FEN."""
        self.pause_analysis()
        self.stale = True
        match.pending = match.suggestion = match.candidate = None
        match.ready = match.auto = False
        self.view.pressed = None
        self.report(message)

    # -------------------------------------------------------- connection

    def enable_control(self):
        if not self.session:
            return
        self.control.setEnabled(True)
        self.whole.setEnabled(True)
        self.gesture.setEnabled(True)
        self.control.setChecked(True)

    def set_control(self, enabled):
        self.view.control = enabled
        self.view.anchor = None
        if self.session:
            self.append('Mirror controls Android' if enabled else 'Mirror input disabled')

    def set_whole(self, enabled):
        self.view.whole = enabled
        if enabled:
            self.append('Whole screen input enabled: mirror clicks can reach outside the board.')

    def disconnect(self):
        session, self.session = self.session, None
        if session:
            try:
                session.__exit__(None, None, None)
            except (RuntimeError, OSError, subprocess.TimeoutExpired):
                self.append('ADB disconnected during cleanup.')

    def toggle_device(self):
        """Connect to or disconnect from the Android device."""
        if self.session:
            self.disconnect()
        else:
            try:
                session = connect()
                self.device = session.__enter__()
                self.session = session
            except (OSError, RuntimeError, subprocess.TimeoutExpired) as e:
                self.mode.setCurrentIndex(0)
                self.append(f'Connection failed: {e}. Using demo.')
        self.reset()
        self.detect = bool(self.session)

    def outside_touch(self, point):
        """Rate-limited notice for mirror clicks outside the board."""
        now = time.monotonic()
        if now - self.last_outside < 2:
            return
        self.last_outside = now
        self.append(f'Click outside board ignored at {point}')
        self.report('Click outside board ignored')

    def forward_touch(self, action, point, size):
        """Inject a mirror touch; verify geometry before every new press."""
        if not self.session:
            return
        if self.match and not self.whole.isChecked():
            x, y, right, bottom = self.match.reader.box
            if not (x <= point[0] <= right and y <= point[1] <= bottom):
                self.outside_touch(point)
                if action == 1:
                    self.view.pressed = None
                return
        if action == 0:
            if self.match and self.device.image and not self.check_geometry(self.device.image):
                self.view.pressed = None
                return
            self.auto.setChecked(False)
            self.toggle_auto(False)
        try:
            self.device.pointer(action, point, size)
            if action == 1:
                self.append(f'Touch sent at {point}')
        except (OSError, RuntimeError) as e:
            self.append(f'Touch failed: {e}')
            self.control.setChecked(False)
            self.view.pressed = None

    # ------------------------------------------------------- calibration

    def switch_side(self):
        """Flip which colour we play and recalibrate on the live frame."""
        self.white = not self.white
        self.reset()
        if self.session and self.device.image:
            try:
                box = detect_board(self.device.image)
            except ValueError as e:
                self.enable_control()
                self.report(f'{e} Use Set FEN or drag across the board to calibrate.')
                return
            self.calibrate(box, automatic=False)

    def reset(self):
        """Drop the current match and rebuild the demo or device state."""
        self.invalidate()
        self.match = self.view.anchor = self.view.pressed = None
        self.history_match = None
        self.last_box = None
        self.control.setEnabled(bool(self.session))
        self.whole.setEnabled(bool(self.session))
        self.gesture.setEnabled(bool(self.session))
        self.control.setChecked(bool(self.session))
        self.whole.setChecked(False)
        self.stale = False
        self.detect = False
        self.move.clear()
        self.history.setText('Moves')
        self.flip.setText('White bottom' if self.white else 'Black bottom')
        self.source.setText(f'scrcpy {self.device.version}' if self.session else 'Local demo')
        self.link.setText('Disconnect' if self.session else 'Connect Android')
        if not self.session:
            self.device = Demo(self.white)
            self.calibrate((0, 0, 640, 640))
        else:
            self.report('Drag to calibrate, enter Set FEN, or use Control phone for direct taps.')
        self.view.show_frame(self.device.image, self.match)

    def calibrate(self, box, automatic=True):
        """Build a fresh Reader from the current frame and start tracking."""
        self.pause_analysis()
        self.view.anchor = self.view.pressed = None
        image = self.device.image if self.device else None
        if image is None:
            self.enable_control()
            self.report('No frame to calibrate from. Use Set FEN or drag across the board.')
            return False
        self.last_box = box
        try:
            reader = Reader(image, box, None if automatic else self.white)
        except ValueError as e:
            self.enable_control()
            message = str(e)
            if 'Ambiguous opening' in message:
                message += ' Use Set FEN for a mid-game position, or reset the game and drag-calibrate.'
            else:
                message += ' Use Set FEN or drag across the board to calibrate.'
            self.report(message)
            return False
        self.white = reader.white
        self.flip.setText('White bottom' if self.white else 'Black bottom')
        self.match = Match(reader, self.white)
        self.history.setText('Moves')
        self.history_match = None
        self.move.clear()
        self.last_box = box
        self.stale = False
        if self.session:
            self.enable_control()
        else:
            self.control.setEnabled(False)
            self.whole.setEnabled(False)
            self.gesture.setEnabled(False)
            self.control.setChecked(False)
        self.append(f'Board detected {box}\n{self.match.board.fen()}')
        return True

    def find(self):
        """Find board button: locate the board on the newest frame."""
        self.pause_analysis()
        self.view.anchor = self.view.pressed = None
        self.enable_control()
        if not self.device or not self.device.image:
            self.detect = True
            self.report('Waiting for a frame to find the board...')
            return False
        self.detect = False
        return self.find_in_image(self.device.image)

    def find_in_image(self, image):
        """Locate and (re)calibrate the board, keeping a healthy match."""
        self.view.anchor = self.view.pressed = None
        if self.match:
            m = self.match
            try:
                box = detect_board(image)
            except ValueError as e:
                self.enable_control()
                self.report(f'{e} Current match kept. Use Set FEN or drag to calibrate.')
                return False
            try:
                reader = make_reader(image, box, self.white, m.board)
            except ValueError as e:
                self.enable_control()
                self.report(f'{e} Current match kept. Use Set FEN if the position changed.')
                return False
            m.reader = reader
            m.pending = m.suggestion = m.candidate = None
            m.ready = m.auto = False
            m.changed = time.monotonic()
            m.status = 'Checking position'
            self.last_box = box
            self.stale = False
            self.enable_control()
            self.append(f'Board re-found {box}\n{m.board.fen()}')
            return True
        try:
            box = detect_board(image)
        except ValueError as e:
            self.enable_control()
            self.report(f'{e} Use Set FEN or drag across the board to calibrate.')
            return False
        if self.calibrate(box):
            return True
        self.enable_control()
        return False

    def set_fen(self, fen=None):
        """Start tracking from an explicit FEN on the current frame."""
        if fen is None:
            current = self.match.board.fen() if self.match else ''
            fen, ok = QInputDialog.getText(self, 'Set FEN', 'Position FEN:', text=current)
            if not ok:
                self.append('Set FEN cancelled.')
                return False
        text = (fen or '').strip()
        if not text:
            self.report('Invalid FEN: empty input.')
            return False
        try:
            board = chess.Board(text)
        except ValueError as e:
            self.report(f'Invalid FEN: {e}')
            return False
        if not board.is_valid():
            self.report('Invalid FEN: position is not legal.')
            return False
        if not self.device or self.device.image is None:
            self.report('No live frame available. Connect Android or wait for a frame, then Set FEN.')
            return False
        image = self.device.image
        box = self.match.reader.box if self.match else self.last_box
        if box is None:
            try:
                box = detect_board(image)
            except ValueError as e:
                self.report(f'{e} Drag across the board or Find board, then Set FEN.')
                return False
        try:
            reader = make_reader(image, box, None, board)
        except ValueError as e:
            self.report(f'Could not start from FEN: {e}')
            return False
        self.pause_analysis()
        old_white = self.white
        self.white = reader.white
        self.flip.setText('White bottom' if self.white else 'Black bottom')
        self.match = Match(reader, self.white)
        self.view.anchor = self.view.pressed = None
        self.view.show_frame(image, self.match)
        self.history.setText('Moves')
        self.history_match = None
        self.last_box = box
        self.detect = False
        self.stale = False
        self.move.clear()
        if self.session:
            self.control.setEnabled(True)
            self.whole.setEnabled(True)
            self.gesture.setEnabled(True)
            self.control.setChecked(True)
        else:
            self.control.setEnabled(False)
            self.whole.setEnabled(False)
            self.gesture.setEnabled(False)
            self.control.setChecked(False)
        if self.white != old_white:
            self.append(f'Side mismatch: live board shows {side_name(self.white)} at the bottom; '
                        f'flipped view from {side_name(old_white)}.')
        if board.turn != self.white:
            self.append(f'Side mismatch: FEN has {side_name(board.turn)} to move with '
                        f'{side_name(self.white)} at the bottom. Waiting for {side_name(board.turn)}; '
                        f'press Flip side (F) if needed.')
        self.append(f'FEN set {box}\n{self.match.board.fen()}')
        self.report(f'Tracking {side_name(self.white)} bottom from FEN.')
        return True

    # --------------------------------------------------------- move play

    def toggle_auto(self, active):
        if self.match:
            self.match.auto = active
            self.append('Autoplay enabled' if active else 'Autoplay paused')

    def send(self):
        """Play the suggested move; never recalibrates, refuses on change.

        The geometry check runs with recalibrate=False so a moved or flipped
        board becomes the stale-match flow instead of a silent retarget, and
        Match.send's own mismatch flag feeds the same flow.
        """
        if not self.match or self.view.pressed:
            return
        if self.stale:
            self.mark_stale(self.match, 'Board changed. Press Find board or Set FEN.')
            return
        if self.session and self.device.image and not self.check_geometry(self.device.image,
                                                                          recalibrate=False):
            self.append('Move refused: board position or side changed.')
            return
        try:
            if self.session:
                self.device.drag = self.gesture.currentIndex() == 1
            self.match.send(self.device, time.monotonic())
            if self.match.mismatch:
                self.mark_stale(self.match, 'Board changed. Press Find board or Set FEN.')
                return
            if self.match.pending:
                self.append('Pending confirmation: '+self.match.pending.uci())
        except (OSError, RuntimeError) as e:
            self.append(f'Touch failed: {e}')
            self.match.auto = False
        self.play.setEnabled(False)

    def finish_job(self):
        """Collect a finished engine/AI job and apply its move."""
        if not self.job or not self.job.done():
            return
        job, self.job = self.job, None
        if not self.match or self.context != (self.revision, self.match.board.fen()):
            self.append('Discarded stale result.')
            return
        try:
            move = job.result()
            if self.match.board.turn == self.white:
                self.match.suggestion = move
            else:
                self.device.move(move)
        except Exception as e:
            self.failed = True
            self.match.auto = False
            self.append(str(e) if isinstance(e, RuntimeError) else type(e).__name__)

    # ------------------------------------------------------ tracking loop

    def tick(self):
        """Main loop: fresh frames, geometry checks, observation, analysis."""
        if self.device.error:
            self.append(self.device.error)
            self.disconnect()
            self.reset()
        image = self.device.image
        if not self.fen_applied and image:
            self.fen_applied = True
            self.set_fen(self.start_fen)
        if self.detect and image:
            self.detect = False
            self.find_in_image(image)
        self.finish_job()
        m = self.match
        self.auto.setEnabled(bool(m) and not self.failed)
        if not m or self.view.pressed:
            self.view.show_frame(image, m)
            return
        now = time.monotonic()
        # Paint every fresh frame (about 15 per second); recognition is the
        # expensive part, so it runs at most 12 times per second and the
        # geometry check at its own slower interval.
        seq = getattr(self.device, 'seq', None)
        fresh = seq is None or seq != self.last_seq
        if seq is not None:
            self.last_seq = seq
        if (fresh and now - self.last_paint > 1 / 15) or now - self.last_paint > .5:
            self.view.show_frame(image, m)
            self.last_paint = now
        if not fresh or now - self.last_observe < .08:
            return
        self.last_observe = now
        if self.session and image and now >= self.next_check:
            self.next_check = now + GEOMETRY_INTERVAL
            if not self.check_geometry(image):
                self.auto.setChecked(False)
                self.auto.setEnabled(False)
                self.play.setEnabled(False)
                return
        if self.stale:
            self.auto.setChecked(False)
            self.auto.setEnabled(False)
            self.play.setEnabled(False)
            return
        count = len(m.board.move_stack)
        try:
            m.observe(image, now)
        except ValueError as e:
            self.reset()
            self.report(str(e))
            return
        if len(m.board.move_stack) != count:
            self.failed = False
            self.append('Confirmed: '+' '.join(x.uci() for x in m.board.move_stack[count:]))
        opponent = (not self.session and self.device.board.turn != self.white
                    and now >= self.device.next and self.device.board.fen() == m.board.fen()
                    and not m.board.is_game_over())
        if not self.failed and not self.job and (opponent or (m.ready and not m.suggestion)):
            self.context = self.revision, m.board.fen()
            ai = self.mode.currentIndex() == 1 and not opponent
            model = self.model.currentText().strip() if ai else None
            if ai and not model:
                self.failed = True
                m.auto = False
                self.append('Select a model.')
            else:
                self.job = self.pool.submit(choose, m.board.copy(), self.engine,
                                            self.seconds.value(), model, self.output.emit)
        if m.ready and m.suggestion and m.auto:
            self.send()
        self.auto.setChecked(m.auto)
        ready = bool(m.ready and m.suggestion)
        self.play.setEnabled(ready)
        self.report('Analysis paused. See output and retry.' if self.failed else m.status)
        self.move.setText(f'{m.board.san(m.suggestion)}   {m.suggestion.uci()}' if ready else '')
        if self.history_match is not m or count != len(m.board.move_stack):
            self.history_match = m
            try:
                moves = m.history_san()
            except (ValueError, AssertionError, IndexError) as e:
                moves = ''
                self.append(f'Move history unavailable: {e}')
            self.history.setText('Moves: '+moves[-130:] if moves else 'Moves')

    def closeEvent(self, event):
        self.timer.stop()
        self.disconnect()
        event.accept()


def main():
    """Parse arguments, run the acceptance tests, or open the window."""
    parser = argparse.ArgumentParser(description='Boardline / Android chess practice')
    parser.add_argument('--demo', action='store_true')
    parser.add_argument('--side', choices=['white', 'black'], default='white')
    parser.add_argument('--time', type=float, default=.45)
    parser.add_argument('--engine', default=os.environ.get('STOCKFISH', 'stockfish'))
    parser.add_argument('--mode', choices=['stockfish', 'ai'], default='stockfish')
    parser.add_argument('--model', default=MODEL)
    parser.add_argument('--fen', help='start tracking from a FEN once the first frame arrives')
    parser.add_argument('--test', action='store_true')
    args = parser.parse_args()
    if args.test:
        os.environ['QT_QPA_PLATFORM'] = 'offscreen'
        from checks import check
        return check(args.engine)
    app = QApplication([])
    with chess.engine.SimpleEngine.popen_uci(args.engine) as engine, ThreadPoolExecutor(1) as pool:
        engine.configure({'Threads': max(1, (os.cpu_count() or 4) - 2), 'Hash': 256})
        window = Window(engine, pool, args)
        window.show()
        app.exec()


if __name__ == '__main__':
    main()
