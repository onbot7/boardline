#!/usr/bin/env python3
"""Boardline thin viewer: phone mirror frames plus board overlay, no controls.

Reads the worker's latest JPEG frame (<socket base>.frame.jpg), the control
state JSON (<socket base>.state.json) and subscribes to the worker socket for
geometry/board events and clean shutdown (EOF closes the window).  All input
and commands stay in the tmux control/log panes.
"""

import argparse
import json
import math
import os
import socket
import sys
import threading
import time

from PyQt6.QtCore import QPointF, QRect, QRectF, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QFont, QImage, QPainter, QPen, QPolygonF
from PyQt6.QtWidgets import QApplication, QWidget

import frame_ring

#: Fallback repaint timer; normal updates come from worker socket events.
VIEW_INTERVAL_MS = 250


def derived_path(socket_path, suffix):
    base = socket_path[:-5] if socket_path.endswith('.sock') else socket_path
    return base + suffix


class SocketThread(threading.Thread):
    """Read-only worker socket subscriber: state events plus EOF detection."""

    def __init__(self, path, timeout=30.0, notify=None):
        super().__init__(name='viewer-socket', daemon=True)
        self.path = path
        self.timeout = timeout
        self.notify = notify
        self.lock = threading.Lock()
        self.connected = threading.Event()
        self.disconnected = threading.Event()
        self.stop_event = threading.Event()
        self.geometry = None
        self.board = None
        self.ready = None
        self.state = None
        self.sock = None

    def run(self):
        deadline = time.monotonic() + self.timeout
        sock = None
        while time.monotonic() < deadline and not self.stop_event.is_set():
            try:
                candidate = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                candidate.settimeout(0.5)
                candidate.connect(self.path)
                sock = candidate
                break
            except OSError:
                try:
                    candidate.close()
                except OSError:
                    pass
                time.sleep(0.1)
        if sock is None:
            self.disconnected.set()
            self._notify({'ev': 'disconnected'})
            return
        self.sock = sock
        self.connected.set()
        sock.settimeout(None)
        buf = b''
        try:
            while not self.stop_event.is_set():
                data = sock.recv(4096)
                if not data:
                    break
                buf += data
                while b'\n' in buf:
                    line, buf = buf.split(b'\n', 1)
                    if not line.strip():
                        continue
                    try:
                        obj = json.loads(line.decode('utf-8'))
                    except (ValueError, UnicodeDecodeError):
                        continue
                    self._dispatch_event(obj)
        except OSError:
            pass
        finally:
            try:
                sock.close()
            except OSError:
                pass
            self.disconnected.set()
            self._notify({'ev': 'disconnected'})

    def _notify(self, obj):
        if self.notify is not None:
            try:
                self.notify(obj)
            except Exception:
                pass

    def _dispatch_event(self, obj):
        ev = obj.get('ev')
        with self.lock:
            if ev == 'ready':
                self.ready = obj
            elif ev == 'geometry':
                self.geometry = obj
            elif ev == 'board':
                self.board = obj
                self.geometry = {
                    'ev': 'geometry', 'ok': True,
                    'box': obj.get('box'), 'white': obj.get('white'),
                    'side': obj.get('side'), 'size': obj.get('size'),
                }
            elif ev == 'state':
                self.state = obj
        if ev in ('frame', 'state', 'geometry', 'board', 'ready'):
            self._notify(obj)

    def snapshot(self):
        with self.lock:
            return {'ready': self.ready, 'geometry': self.geometry,
                    'board': self.board, 'state': self.state}

    def stop(self):
        self.stop_event.set()
        sock = self.sock
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass


class Viewer(QWidget):
    """Frameless-content Qt viewer: mirror frame plus recognised-board overlay."""

    socket_event = pyqtSignal(dict)

    def __init__(self, socket_path, frame_path=None, state_path=None):
        super().__init__()
        self.socket_path = socket_path
        self.frame_path = frame_path or derived_path(socket_path, '.frame.jpg')
        self.state_path = state_path or derived_path(socket_path, '.state.json')
        self.frame = None
        self.frame_view = None
        self.frame_buffer = None
        self.frame_stat = None
        self.state = None
        self.state_stat = None
        self.state_from_socket = False
        self.view = QRect()
        self.coord_size = (1, 1)
        self.closed = False
        self.closed_by_socket = False
        self.paint_count = 0
        self.setWindowTitle('Boardline viewer')
        self.resize(480, 860)
        self.setMinimumSize(300, 400)
        self.socket_event.connect(self.on_socket_event)
        self.ring = frame_ring.FrameRingReader(socket_path=socket_path)
        self.socket = SocketThread(socket_path,
                                   notify=lambda obj: self.socket_event.emit(obj))
        self.socket.start()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.tick)
        self.timer.start(VIEW_INTERVAL_MS)

    def on_socket_event(self, obj):
        if not isinstance(obj, dict):
            return
        ev = obj.get('ev')
        if ev == 'disconnected':
            self.closed_by_socket = True
            self.close()
            return
        if ev == 'state':
            self.state = obj
            self.state_from_socket = True
        elif ev == 'frame':
            self.read_frame()
        self.update()

    # ----------------------------------------------------------- files

    def read_frame(self):
        if self.ring is not None:
            view = self.ring.latest(force=True)
            if view is not None:
                if (self.frame is not None and self.frame_view is not None
                        and self.frame_view.seq == view.seq
                        and self.frame_view.valid()):
                    return False
                image = QImage(view.buffer, view.width, view.height, view.stride,
                               QImage.Format.Format_RGB888)
                if image.isNull():
                    return False
                self.frame_view = view
                self.frame_buffer = view.buffer
                self.frame = image
                self.frame_stat = None
                return True
        try:
            st = os.stat(self.frame_path)
        except OSError:
            return False
        key = (st.st_mtime_ns, st.st_size, st.st_ino)
        if key == self.frame_stat:
            return False
        try:
            with open(self.frame_path, 'rb') as f:
                data = f.read()
        except OSError:
            return False
        image = QImage.fromData(data)
        if image.isNull():
            return False
        self.frame = image.convertToFormat(QImage.Format.Format_RGB888)
        self.frame_view = None
        self.frame_buffer = None
        self.frame_stat = key
        return True

    def read_state(self):
        if self.state_from_socket:
            return False
        try:
            st = os.stat(self.state_path)
        except OSError:
            return False
        key = (st.st_mtime_ns, st.st_size, st.st_ino)
        if key == self.state_stat:
            return False
        try:
            with open(self.state_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
        except (OSError, ValueError):
            return False
        if not isinstance(data, dict):
            return False
        self.state = data
        self.state_stat = key
        return True

    def tick(self):
        if self.socket.disconnected.is_set():
            self.closed_by_socket = True
            self.close()
            return
        self.read_frame()
        self.read_state()
        self.update()

    # ----------------------------------------------------------- paint

    def map_point(self, x, y):
        vw, vh = self.coord_size
        v = self.view
        return QPointF(v.x() + x * v.width() / max(1, vw),
                       v.y() + y * v.height() / max(1, vh))

    def square_center(self, square, box, white_bottom):
        order = int(square) ^ (56 if white_bottom else 7)
        col, row = order % 8, order // 8
        x = box[0] + (box[2] - box[0]) * (col + .5) / 8
        y = box[1] + (box[3] - box[1]) * (row + .5) / 8
        return self.map_point(x, y)

    def draw_arrow(self, p, from_sq, to_sq, box, white_bottom, color, width):
        """Draw a round-capped arrow between two squares; return its tip."""
        a = self.square_center(from_sq, box, bool(white_bottom))
        z = self.square_center(to_sq, box, bool(white_bottom))
        dx, dy = z.x() - a.x(), z.y() - a.y()
        length = math.hypot(dx, dy)
        if length <= 1:
            return None
        step = min(26.0, length * 0.4)
        ux, uy = dx * step / length, dy * step / length
        d = QPointF(ux, uy)
        wing = QPointF(-uy * 0.55, ux * 0.55)
        p.setPen(QPen(color, width, Qt.PenStyle.SolidLine,
                      Qt.PenCapStyle.RoundCap))
        p.drawLine(a, z - d * 0.7)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(color)
        p.drawPolygon(QPolygonF([z, z - d + wing, z - d - wing]))
        return z

    def square_rect(self, square, box, white_bottom):
        order = int(square) ^ (56 if white_bottom else 7)
        col, row = order % 8, order // 8
        x0 = box[0] + (box[2] - box[0]) * col / 8
        y0 = box[1] + (box[3] - box[1]) * row / 8
        x1 = box[0] + (box[2] - box[0]) * (col + 1) / 8
        y1 = box[1] + (box[3] - box[1]) * (row + 1) / 8
        a = self.map_point(x0, y0)
        b = self.map_point(x1, y1)
        return QRectF(a, b).normalized()

    def paintEvent(self, event):
        self.paint_count += 1
        p = QPainter(self)
        p.fillRect(self.rect(), QColor('#0b0d10'))
        state = self.state or {}
        sock = self.socket.snapshot()
        geom = sock.get('geometry') if sock else None
        status = state.get('status', '')
        stale = bool(state.get('stale'))
        failed = bool(state.get('failed'))

        box = state.get('box')
        white_bottom = state.get('white_bottom')
        size = state.get('size')
        if not box and isinstance(geom, dict) and geom.get('ok'):
            box = geom.get('box')
        if white_bottom is None and isinstance(geom, dict):
            white_bottom = geom.get('white')
        if not size and isinstance(geom, dict):
            size = geom.get('size')
        if white_bottom is None:
            white_bottom = True

        frame = self.frame
        if (frame is None or self.frame_view is None
                or not self.frame_view.valid()):
            self.read_frame()
            frame = self.frame
            if (frame is not None and self.frame_view is not None
                    and not self.frame_view.valid()):
                frame = None
        if frame is not None and not frame.isNull():
            p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
            iw, ih = frame.width(), frame.height()
            scale = min(self.width() / max(1, iw), self.height() / max(1, ih))
            tw = max(1, round(iw * scale))
            th = max(1, round(ih * scale))
            self.view = QRect((self.width() - tw) // 2, (self.height() - th) // 2, tw, th)
            self.coord_size = (int(size[0]), int(size[1])) if (
                isinstance(size, (list, tuple)) and len(size) == 2
                and int(size[0]) > 0 and int(size[1]) > 0) else (iw, ih)
            p.drawImage(self.view, frame)
        else:
            self.view = QRect(0, 0, self.width(), self.height())
            self.coord_size = (max(1, self.width()), max(1, self.height()))
            p.setPen(QColor('#9ca3af'))
            p.setFont(QFont('DejaVu Sans', 11))
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter,
                       'Waiting for frames from the mirror worker')

        have_geometry = (frame is not None and isinstance(box, (list, tuple))
                         and len(box) == 4)
        if have_geometry:
            try:
                bx = [float(v) for v in box]
            except (TypeError, ValueError):
                have_geometry = False
                bx = []
        else:
            bx = []

        # Last-move square highlights (cheap, drawn under the arrow/outline).
        last_move = state.get('last_move')
        if have_geometry and isinstance(last_move, dict):
            for key in ('from', 'to'):
                square = last_move.get(key)
                if isinstance(square, int) and 0 <= square < 64:
                    p.fillRect(self.square_rect(square, bx, bool(white_bottom)),
                               QColor(250, 220, 60, 75))

        # Suggestion arrow from match.suggestion.
        suggestion = state.get('suggestion')
        if have_geometry and isinstance(suggestion, dict) and not stale:
            a_sq, z_sq = suggestion.get('from'), suggestion.get('to')
            if isinstance(a_sq, int) and isinstance(z_sq, int):
                self.draw_arrow(p, a_sq, z_sq, bx, white_bottom,
                                QColor('#2dd4bf'), 5)

        # Promotion arrow: gold arrow from pawn to promotion square plus a
        # ring around the destination so the manual tap is obvious.
        promote = state.get('promote')
        if have_geometry and isinstance(promote, dict) and not stale:
            p_sq, q_sq = promote.get('from'), promote.get('to')
            if isinstance(p_sq, int) and isinstance(q_sq, int):
                gold = QColor('#f59e0b')
                z = self.draw_arrow(p, p_sq, q_sq, bx, white_bottom, gold, 7)
                if z is not None:
                    radius = max(12.0, abs(bx[2] - bx[0]) / 8 * 0.36)
                    p.setBrush(Qt.BrushStyle.NoBrush)
                    p.setPen(QPen(gold, 4))
                    p.drawEllipse(z, radius, radius)

        # Board box outline.
        if have_geometry:
            tl = self.map_point(bx[0], bx[1])
            br = self.map_point(bx[2], bx[3])
            pen_color = QColor('#f59e0b') if (stale or failed) else QColor('#2dd4bf')
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(pen_color, 2))
            p.drawRect(QRectF(tl, br).normalized())

        # Side/bottom label.
        side_text = f"{'White' if white_bottom else 'Black'} bottom"
        mode = state.get('mode') or (sock.get('ready') or {}).get('mode')
        if mode:
            side_text += f'  {str(mode).upper()}'
        p.save()
        p.setFont(QFont('DejaVu Sans', 11, QFont.Weight.Bold))
        fm = p.fontMetrics()
        label_rect = QRectF(12, 12, fm.horizontalAdvance(side_text) + 22, fm.height() + 14)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(11, 13, 16, 200))
        p.drawRoundedRect(label_rect, 6, 6)
        p.setPen(QColor('#e5e7eb'))
        p.drawText(label_rect, Qt.AlignmentFlag.AlignCenter, side_text)
        p.restore()

        # Stale / mismatch banner.
        banner = None
        if state:
            if stale or failed or status.startswith('Board mismatch'):
                prefix = 'STALE: ' if stale else 'ALERT: '
                banner = prefix + (status or 'Board changed. Press Find board or Set FEN.')
            elif isinstance(state.get('promote'), dict):
                pr = state['promote']
                banner = (f"PROMOTE {pr.get('from_name', '')} -> {pr.get('to_name', '')}: "
                          f"pick {pr.get('piece_name', 'Queen')} in the phone popup")
        if banner:
            banner_rect = QRectF(12, 56, self.width() - 24, 58)
            p.save()
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor('#b91c1c') if failed and not stale else QColor('#b45309'))
            p.drawRoundedRect(banner_rect, 8, 8)
            p.setPen(QColor('#ffffff'))
            p.setFont(QFont('DejaVu Sans', 10, QFont.Weight.Bold))
            p.drawText(banner_rect.adjusted(10, 6, -10, -6),
                       Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap, banner)
            p.restore()

        # Bottom status bar.
        bar_h = 38
        bar = QRect(0, self.height() - bar_h, self.width(), bar_h)
        p.fillRect(bar, QColor(11, 13, 16, 205))
        p.setPen(QColor('#e5e7eb'))
        p.setFont(QFont('DejaVu Sans', 10))
        left_text = status or ('Waiting for control state...' if not state else '')
        p.drawText(QRect(12, bar.y(), self.width() - 24, bar_h),
                   Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, left_text)
        if isinstance(suggestion, dict):
            right = f"{suggestion.get('san', '')}  {suggestion.get('uci', '')}".strip()
            if right:
                p.setPen(QColor('#2dd4bf'))
                p.setFont(QFont('DejaVu Sans', 10, QFont.Weight.Bold))
                p.drawText(QRect(12, bar.y(), self.width() - 24, bar_h),
                           Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight, right)
        p.end()

    # ---------------------------------------------------------- lifecycle

    def closeEvent(self, event):
        self.timer.stop()
        self.socket.stop()
        self.frame = None
        self.frame_view = None
        self.frame_buffer = None
        if self.ring is not None:
            self.ring.close()
        self.closed = True
        event.accept()


def main():
    parser = argparse.ArgumentParser(description='Boardline thin viewer')
    parser.add_argument('--socket', default=f'/tmp/boardline-{os.getuid()}.sock')
    parser.add_argument('--frame', default=None,
                        help='JPEG frame path (default <socket base>.frame.jpg)')
    parser.add_argument('--state', default=None,
                        help='state JSON path (default <socket base>.state.json)')
    args = parser.parse_args()
    app = QApplication([sys.argv[0]])
    app.setApplicationName('Boardline viewer')
    viewer = Viewer(args.socket, args.frame, args.state)
    viewer.show()
    # Default layout: the mirror viewer takes the right 45 percent of the
    # primary screen; the CLI terminal is tiled to the left 55 percent by
    # bin/boardline-cli.
    screen = app.primaryScreen().availableGeometry()
    width = max(380, int(screen.width() * 0.45))
    viewer.setGeometry(screen.x() + screen.width() - width, screen.y(),
                       width, screen.height())
    return app.exec()


if __name__ == '__main__':
    sys.exit(main())
