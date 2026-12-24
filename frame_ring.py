"""Shared-memory 3-slot seqlock frame ring for the mirror worker -> viewer.

Layout in /dev/shm/boardline-<uid>.frames (one file per socket base):

    header  (32 bytes): magic 8s, version I, slots I, slot_size Q, write_seq Q
    slot    (header 24 bytes + slot_size bytes):
        seq Q (odd while being written, even when complete)
        width I, height I, stride I, format I (0 = RGB888)

The writer copies raw RGB bytes into the next slot round-robin and bumps the
sequence numbers.  Readers map the file once and wrap the slot memory without
copying (viewer QImage) or with numpy (recogniser).  A seqlock check tells a
reader whether the slot it wrapped is still valid when the time comes to use
it.

No Qt or project imports so workers can use it directly.
"""

import mmap
import os
import struct

MAGIC = b'BLFRAME1'
VERSION = 1
SLOTS = 3
HEADER = struct.Struct('<8sIIQQ')
SLOT_HEADER = struct.Struct('<QIIII')
HEADER_WRITE_SEQ_OFFSET = 24
#: Longest scrcpy side is 1600 px; square worst case 1600x1600 RGB.
MAX_SIDE = 1600
SLOT_SIZE = MAX_SIDE * MAX_SIDE * 3


def ring_path(socket_path):
    """Shared-memory ring path for one worker socket."""
    name = os.path.basename(str(socket_path))
    if name.endswith('.sock'):
        name = name[:-5]
    if os.path.isdir('/dev/shm') and os.access('/dev/shm', os.W_OK):
        root = '/dev/shm'
    else:
        root = os.path.dirname(os.path.abspath(str(socket_path)))
    return os.path.join(root, f'{name}.frames')


class FrameRingWriter:
    """Write RGB frames into the shared-memory ring with a seqlock."""

    def __init__(self, path, slots=SLOTS, slot_size=SLOT_SIZE):
        self.path = path
        self.slots = int(slots)
        self.slot_size = int(slot_size)
        self.slot_stride = SLOT_HEADER.size + self.slot_size
        self.total = HEADER.size + self.slots * self.slot_stride
        self.fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.ftruncate(self.fd, self.total)
            self.mm = mmap.mmap(self.fd, self.total)
        except Exception:
            os.close(self.fd)
            self.fd = None
            self.mm = None
            raise
        HEADER.pack_into(self.mm, 0, MAGIC, VERSION, self.slots,
                         self.slot_size, 0)
        self.write_seq = 0
        self.published = 0

    def publish(self, image):
        """Copy one PIL RGB image into the next ring slot."""
        if image.mode != 'RGB':
            image = image.convert('RGB')
        width, height = image.size
        stride = width * 3
        data = image.tobytes()
        if len(data) > self.slot_size:
            raise ValueError('Frame too large for shared-memory ring')
        slot = self.write_seq % self.slots
        base = HEADER.size + slot * self.slot_stride
        # Mark the slot busy (odd sequence), write metadata and pixels, then
        # publish it with an even sequence.
        old = struct.unpack_from('<Q', self.mm, base)[0]
        seq = old + 1
        SLOT_HEADER.pack_into(self.mm, base, seq, width, height, stride, 0)
        data_off = base + SLOT_HEADER.size
        self.mm[data_off:data_off + len(data)] = data
        SLOT_HEADER.pack_into(self.mm, base, seq + 1, width, height, stride, 0)
        self.write_seq += 1
        self.published += 1
        HEADER.pack_into(self.mm, 0, MAGIC, VERSION, self.slots,
                         self.slot_size, self.write_seq)
        return seq + 1

    def close(self):
        try:
            if self.mm is not None:
                self.mm.close()
        except Exception:
            pass
        self.mm = None
        try:
            if self.fd is not None:
                os.close(self.fd)
        except Exception:
            pass
        self.fd = None


class FrameView:
    """Zero-copy view of one complete ring slot."""

    __slots__ = ('ring', 'seq', 'slot_seq', 'width', 'height', 'stride',
                 'format', 'offset', 'length', 'buffer')

    def __init__(self, ring, seq, slot_seq, width, height, stride, fmt,
                 offset, length):
        self.ring = ring
        self.seq = seq
        self.slot_seq = slot_seq
        self.width = width
        self.height = height
        self.stride = stride
        self.format = fmt
        self.offset = offset
        self.length = length
        # offset points to the sequence word for valid(), not the RGB data.
        pixels = offset + SLOT_HEADER.size
        self.buffer = memoryview(ring.mm)[pixels:pixels + length]

    def valid(self):
        """True while the writer has not started overwriting this slot."""
        try:
            current = struct.unpack_from('<Q', self.ring.mm, self.offset)[0]
        except Exception:
            return False
        return current == self.slot_seq and current % 2 == 0


class FrameRingReader:
    """Map the ring and return the newest complete slot."""

    def __init__(self, path=None, socket_path=None):
        if path is None:
            path = ring_path(socket_path)
        self.path = path
        self.fd = None
        self.mm = None
        self.slots = 0
        self.slot_size = 0
        self.slot_stride = 0
        self.last_seq = 0
        self.last_view = None
        self.error = None
        self.open()

    def open(self):
        try:
            fd = os.open(self.path, os.O_RDONLY)
            st = os.fstat(fd)
            if st.st_size < HEADER.size:
                os.close(fd)
                return False
            mm = mmap.mmap(fd, st.st_size, access=mmap.ACCESS_READ)
            magic, version, slots, slot_size, _ = HEADER.unpack_from(mm, 0)
            if magic != MAGIC or version != VERSION or not slots:
                mm.close()
                os.close(fd)
                return False
            self.fd, self.mm = fd, mm
            self.slots, self.slot_size = slots, slot_size
            self.slot_stride = SLOT_HEADER.size + slot_size
            self.error = None
            self.last_seq = 0
            self.last_view = None
            return True
        except (OSError, ValueError) as e:
            self.error = str(e)
            return False

    def close(self):
        self.last_view = None
        try:
            if self.mm is not None:
                self.mm.close()
        except Exception:
            pass
        self.mm = None
        try:
            if self.fd is not None:
                os.close(self.fd)
        except Exception:
            pass
        self.fd = None

    def latest(self, force=False):
        """Return the newest FrameView, or the previous one if unchanged."""
        if self.mm is None and not self.open():
            return None
        try:
            write_seq = HEADER.unpack_from(self.mm, 0)[4]
        except (struct.error, ValueError):
            return None
        if not write_seq:
            return None
        if not force and write_seq == self.last_seq and self.last_view is not None:
            if self.last_view.valid():
                return self.last_view
        slot = (write_seq - 1) % self.slots
        base = HEADER.size + slot * self.slot_stride
        try:
            slot_seq, width, height, stride, fmt = SLOT_HEADER.unpack_from(
                self.mm, base)
            after = HEADER.unpack_from(self.mm, 0)[4]
        except (struct.error, ValueError):
            return self.last_view if self.last_view and self.last_view.valid() else None
        if slot_seq % 2 or after != write_seq:
            return self.last_view if self.last_view and self.last_view.valid() else None
        length = stride * height
        if (width <= 0 or height <= 0 or stride < width * 3
                or length > self.slot_size):
            return None
        view = FrameView(self, write_seq, slot_seq, width, height, stride,
                         fmt, base, length)
        if not view.valid():
            return self.last_view if self.last_view and self.last_view.valid() else None
        self.last_seq = write_seq
        self.last_view = view
        return view
