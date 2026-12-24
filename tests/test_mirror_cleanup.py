"""Offline test: parsing device scrcpy server processes for cleanup."""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import mirror


def test_parse_scrcpy_server_pids():
    listing = (
        "  PID ARGS                       \n"
        " 8486 sh -c CLASSPATH=/data/local/tmp/scrcpy-server.jar app_process / com.genymobile.scrcpy.Server 4.0 scid=5d382d0b\n"
        " 8488 app_process / com.genymobile.scrcpy.Server 4.0 scid=5d382d0b\n"
        " 8502 app_process / com.genymobile.scrcpy.CleanUp 0 -1 false false -1 -1\n"
        " 9001 python something-else\n"
    )
    assert mirror._scrcpy_server_pids(listing) == ['8486', '8488']
    assert mirror._scrcpy_server_pids(listing.encode()) == ['8486', '8488']
    assert mirror._scrcpy_server_pids('') == []
    print('scrcpy cleanup parser passed')


if __name__ == '__main__':
    test_parse_scrcpy_server_pids()
