"""Offline test: a slow socket reader must not be dropped on EAGAIN."""
import os
import selectors
import socket
import sys
import tempfile
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import workers.mirror_worker as worker_mod


def test_slow_reader_is_queued_not_dropped():
    with tempfile.TemporaryDirectory() as td:
        args = SimpleNamespace(demo=True, side='auto', socket=os.path.join(td, 'bl.sock'),
                               frame=None, engine=None, time=8.0, session='x',
                               log=None, status=None, cmd_file=None, state=None, fen=None)
        worker = worker_mod.Worker(args)
        a, b = socket.socketpair()
        a.setblocking(False)
        b.setblocking(False)
        worker.clients[a] = b''
        worker.selector.register(a, selectors.EVENT_READ, data=a)
        try:
            lines = 200
            for i in range(lines):
                worker._send(a, {'ev': 'state', 'n': i, 'pad': 'x' * 2048})
            # The peer has not read anything; the worker must still hold the
            # connection instead of treating BlockingIOError as a failure.
            assert a in worker.clients, 'client dropped under backpressure'
            received = b''
            for _ in range(2000):
                try:
                    received += b.recv(65536)
                except BlockingIOError:
                    pass
                worker._flush(a)
                if len(received.splitlines()) >= lines and not worker.outbuf:
                    break
            got = received.splitlines()
            assert len(got) == lines, (len(got), lines)
            assert got[-1].endswith(b'}')
            assert a in worker.clients
            assert not worker.outbuf
            # Buffer cap still protects against a permanently stalled reader.
            for i in range(600):
                worker._send(a, {'ev': 'state', 'pad': 'y' * 4096})
                if a not in worker.clients:
                    break
            assert a not in worker.clients, 'stalled reader was never dropped'
        finally:
            if a.fileno() != -1:
                try:
                    worker.selector.unregister(a)
                except (KeyError, ValueError):
                    pass
                a.close()
            b.close()
            worker.selector.close()
    print('slow socket reader backpressure passed')


if __name__ == '__main__':
    test_slow_reader_is_queued_not_dropped()
