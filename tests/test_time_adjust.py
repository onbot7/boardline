"""Offline tests for the think-time adjuster (left/right arrows, commands)."""
import os
import sys
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import workers.control as control_mod
from workers.control import Control


def make_control(seconds=8.0):
    args = SimpleNamespace(socket='/tmp/bl-test.sock', log='/tmp/bl-test.log',
                           status='/tmp/bl-test.status', cmd_file='/tmp/bl-test.cmd',
                           state='/tmp/bl-test.state.json', time=seconds,
                           demo=True, side='white', engine=None, fen=None)
    ctrl = Control(args)
    ctrl.session = SimpleNamespace(seconds=float(seconds), match=None, find=lambda: None,
                                   reset=lambda: None, set_fen=lambda fen: None,
                                   toggle_auto=lambda active: None, send=lambda: None)
    ctrl.write_status = lambda: None
    ctrl.push_state = lambda: None
    ctrl.write_state = lambda: None
    return ctrl


def test_arrow_keys_change_time():
    c = make_control(8.0)
    # ESC [ C = right arrow -> longer thinking time
    assert c.parse_keys('\x1b[C') == ['right']
    assert c.parse_keys('\x1b[D') == ['left']
    for tok in c.parse_keys('\x1b[D\x1b[D\x1b[C'):
        c.run_command(tok, key=True)
    assert c.session.seconds == 7.5, c.session.seconds
    assert c.args.time == 7.5


def test_split_escape_is_buffered():
    c = make_control(8.0)
    assert c.parse_keys('\x1b') == []
    assert c.parse_keys('[') == []
    assert c.parse_keys('D') == ['left']
    c.run_command('left', key=True)
    assert c.session.seconds == 7.5
    # Application cursor mode (ESC O D / ESC O C) is accepted too.
    assert c.parse_keys('\x1bOC') == ['right']
    c.run_command('right', key=True)
    assert c.session.seconds == 8.0


def test_clamps_and_commands():
    c = make_control(0.3)
    c.adjust_time(-1.0)
    assert c.session.seconds == Control.TIME_MIN
    c.adjust_time(1000.0)
    assert c.session.seconds == Control.TIME_MAX
    c.run_command('time 4.5')
    assert c.session.seconds == 4.5
    c.run_command('-')
    assert c.session.seconds == 4.0
    c.run_command('+')
    assert c.session.seconds == 4.5
    logs = []
    c.log = logs.append
    c.run_command('time nope')
    assert any('time needs seconds' in line for line in logs)
    print('time adjuster passed')


if __name__ == '__main__':
    test_arrow_keys_change_time()
    test_split_escape_is_buffered()
    test_clamps_and_commands()
    print('All time-adjuster tests passed')
