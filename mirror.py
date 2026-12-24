"""scrcpy 4.0 and 5.1 video and touch transport.

Wire behaviour (must stay stable, it is verified against real devices):

- The official server JAR (recognised by SHA-256) is pushed to
  /data/local/tmp and started via app_process with tunnel_forward=true, so
  the client connects to an adb-forwarded local port.
- The video socket opens with a \\0 banner, then an ``h264`` magic followed
  by 12-byte packet headers: the top bit announces a (width, height)
  configuration packet, bit 62 marks SPS/PPS config fragments.
- Touches are ControlMessage(2, action, pointerId, x, y, w, h, pressure,
  actionButton, buttons) in big-endian ``>BBQiiHHHII`` layout.
"""

import contextlib
import hashlib
import os
from pathlib import Path
import secrets
import shutil
import socket
import struct
import subprocess
import threading
import time

import av

#: SHA-256 prefixes of the official server JARs we know how to drive.
SERVERS = {
    '84924bd564a1eb6089c872c7521f968058977f91f5ff02514a8c74aff3210f3a': '4.0',
    '7adb82c9634e015df3b34d7eef44a2a0fde4cd2a5d302a886e438e47f15c1739': '5.1',
}

#: Header fields of the H.264 packet framing.
MAGIC = b'h264'
HEADER = '>QI'
CONFIG_BIT = 1 << 62
RESTART_BIT = 1 << 63
MAX_PACKET = 16_777_216
#: Action codes of the scrcpy touch injection message.
DOWN, UP, MOVE = 0, 1, 2


def server_info():
    """Locate the scrcpy server JAR and identify its version by hash."""
    server = os.environ.get('SCRCPY_SERVER_PATH')
    if not server:
        exe = shutil.which('scrcpy')
        if not exe:
            raise RuntimeError("Set SCRCPY_SERVER_PATH to an official scrcpy 5.1 or 4.0 server")
        server = Path(exe).parent.parent / 'share/scrcpy/scrcpy-server'
    server = Path(server)
    version = SERVERS.get(hashlib.sha256(server.read_bytes()).hexdigest())
    if not version:
        raise RuntimeError("Unknown scrcpy server. Use the official 5.1 or 4.0 JAR.")
    return server, version


def frames(stream):
    """Decode an H.264 stream from a scrcpy video socket into PIL images."""
    def read(n):
        data = stream.read(n)
        if len(data) != n:
            raise EOFError("scrcpy disconnected")
        return data

    if read(4) != MAGIC:
        raise ValueError("Expected scrcpy H.264 stream")
    config = b''
    while True:
        flags, length = struct.unpack(HEADER, read(12))
        if flags >> 63:
            # Stream restarted: new dimensions and a fresh decoder.
            size = (flags & 0xffffffff, length)
            decoder = av.CodecContext.create('h264', 'r')
            decoder.thread_count = 1
            config = b''
            continue
        if length > MAX_PACKET:
            raise ValueError("Unexpected video packet size")
        packet = read(length)
        if flags & CONFIG_BIT:
            config += packet
            continue
        for frame in decoder.decode(av.Packet(config + packet)):
            if (frame.width, frame.height) != size:
                raise ValueError("Video dimensions changed")
            yield frame.to_image()
        config = b''


def touch(action, point, size):
    """Serialise one touch-injection control message."""
    return struct.pack('>BBQiiHHHII', 2, action, 0, *point, *size,
                       65535 if action in (DOWN, MOVE) else 0, 0, 0)


class Mirror:
    """One connected scrcpy session: latest frame in, touches out."""

    def __init__(self):
        self.image = None
        self.seq = 0
        self.error = None
        self.drag = False

    def receive(self):
        """Reader-loop body: keep self.image fresh with the latest frame.

        H.264 forces a full decode of every frame, but conversion to a PIL
        image is skipped for every second frame: the UI consumes roughly
        15 frames per second and converting all 30 only burns GIL and
        memory bandwidth.
        """
        try:
            with self.video.makefile('rb') as stream:
                for image in frames(stream):
                    self.seq += 1
                    if self.seq % 2:
                        continue
                    self.image = image
        except Exception as e:
            self.error = f"Video stopped ({type(e).__name__}). Reconnect the device."

    def pointer(self, action, point, size):
        """Send a single touch event, guarding against stale geometry."""
        if self.error or self.image.size != size:
            raise RuntimeError("Display changed. Recalibrate.")
        if not all(0 <= v < limit for v, limit in zip(point, size)):
            raise RuntimeError("Touch outside display")
        self.control.sendall(touch(action, point, size))

    def play(self, points, size):
        """Play a move as two taps, or as one interpolated drag."""
        start, end = points
        if self.drag:
            self.pointer(DOWN, start, size)
            try:
                for step in range(1, 13):
                    time.sleep(.018)
                    point = tuple(round(a+(b-a)*step/12) for a, b in zip(start, end))
                    self.pointer(MOVE, point, size)
            finally:
                self.pointer(UP, end, size)
            return
        for point in points:
            self.pointer(DOWN, point, size)
            time.sleep(.065)
            self.pointer(UP, point, size)
            if point == start:
                time.sleep(.16)


def _scrcpy_server_pids(output):
    """PIDs of scrcpy Server processes in `ps` output."""
    if isinstance(output, bytes):
        output = output.decode('utf-8', 'replace')
    pids = []
    for line in output.splitlines():
        if 'com.genymobile.scrcpy.Server' not in line:
            continue
        head = line.strip().split(None, 1)[0]
        if head.isdigit():
            pids.append(head)
    return pids


def _quiet(fn, *args):
    """Run a best-effort cleanup command without masking the real error."""
    try:
        return fn(*args)
    except Exception:
        return None


@contextlib.contextmanager
def connect():
    """Start scrcpy on one authorised device and yield a live Mirror.

    Everything started here (server process, adb forward, remote JAR) is
    cleaned up when the context exits.
    """
    if not shutil.which('adb'):
        raise RuntimeError("Install adb")
    server, version = server_info()

    def adb(*args):
        result = subprocess.run(['adb', *args], capture_output=True, timeout=15)
        if result.returncode:
            raise RuntimeError("ADB failed. Connect one authorized device or set ANDROID_SERIAL.")
        return result.stdout.strip()

    def stop_existing_scrcpy():
        """Leave at most one scrcpy server on the phone: ours."""
        try:
            listing = adb('shell',
                          'ps -A -o PID,ARGS 2>/dev/null || ps -A 2>/dev/null || ps 2>/dev/null')
        except RuntimeError:
            return 0
        pids = _scrcpy_server_pids(listing)
        for pid in pids:
            try:
                adb('shell', 'kill', pid)
            except RuntimeError:
                pass
        # Per-session JARs from earlier Boardline runs are never reused.
        try:
            adb('shell', 'rm', '-f', '/data/local/tmp/chess-*.jar')
        except RuntimeError:
            pass
        # Forwards of dead scrcpy servers would otherwise hold ports open.
        try:
            forwards = adb('forward', '--list')
        except RuntimeError:
            forwards = ''
        if isinstance(forwards, bytes):
            forwards = forwards.decode('utf-8', 'replace')
        for line in forwards.splitlines():
            parts = line.split()
            if len(parts) >= 3 and 'localabstract:scrcpy_' in parts[2]:
                try:
                    adb('forward', '--remove', parts[1])
                except RuntimeError:
                    pass
        return len(pids)

    scid = f'{secrets.randbits(31):08x}'
    remote = f'/data/local/tmp/chess-{scid}.jar'
    m = Mirror()
    m.version = version
    m.stopped_scrcpy = stop_existing_scrcpy()
    with contextlib.ExitStack() as stack:
        adb('push', str(server), remote)
        stack.callback(_quiet, adb, 'shell', 'rm', '-f', remote)
        port = int(adb('forward', 'tcp:0', 'localabstract:scrcpy_' + scid))
        stack.callback(_quiet, adb, 'forward', '--remove', f'tcp:{port}')
        process = subprocess.Popen([
            'adb', 'shell', f'CLASSPATH={remote}', 'app_process', '/',
            'com.genymobile.scrcpy.Server', version, f'scid={scid}',
            'tunnel_forward=true', 'audio=false', 'clipboard_autosync=false',
            'send_device_meta=false', 'power_on=false', 'cleanup=false',
            'max_size=1600', 'max_fps=30', 'video_codec=h264'
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        stack.callback(_quiet, adb, 'shell', 'pkill', '-f', f'scid={scid}')
        stack.callback(_quiet, process.wait, 4)
        stack.callback(_quiet, process.terminate)
        address = ('127.0.0.1', port)
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline and process.poll() is None:
            video = socket.create_connection(address, timeout=2)
            try:
                if video.recv(1) == b'\0':
                    break
            except OSError:
                pass
            video.close()
            time.sleep(.1)
        else:
            raise RuntimeError("scrcpy server did not start. Check version and USB debugging.")
        m.video = stack.enter_context(video)
        m.video.settimeout(None)
        m.control = stack.enter_context(socket.create_connection(address, timeout=2))
        m.control.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        threading.Thread(target=m.receive, daemon=True).start()
        try:
            yield m
        finally:
            with contextlib.suppress(OSError):
                m.video.shutdown(socket.SHUT_RDWR)
