<p align="center"><img src="assets/boardline-256.png" width="140" alt="Boardline knight icon"></p>

# Boardline

Boardline reads a chess board shown on an Android phone over USB (scrcpy 5.1),
asks Stockfish for the best move, draws it on a desktop mirror of the phone
and plays it with touch injection. An optional AI mode asks the local
`opencode` CLI for a move and a short explanation.

The primary interface is a tmux session with three panes (`bin/boardline-cli`)
and a thin PyQt6 viewer window showing the phone screen, the board outline,
the suggestion arrow and the move state. A Qt control window (`./run`) still
exists for interactive use and is what `./run --test` drives.

## Install

One line, no checkout needed:

```
curl -fsSL https://raw.githubusercontent.com/onbot7/boardline/main/install.sh | bash
```

Or from a checkout:

```
./install.sh
```

After installing, run `boardline` from a terminal (installed as
`~/.local/bin/boardline`) or `bin/boardline-cli` directly. `boardline doctor`
checks the Python environment, engine, tmux, adb/phone, scrcpy server and
display before starting.

The installer detects the distribution and installs the system packages with
sudo: apt (Debian, Ubuntu, Mint, Pop), dnf/yum (Fedora, RHEL), pacman (Arch,
Manjaro), zypper (openSUSE), apk (Alpine); NixOS uses `runtime.nix` instead.
It then downloads and verifies the scrcpy 5.1 server, creates the Python
environment (requirements plus PyQt6), and installs a `boardline` launcher in
`~/.local/bin`, the `boardline.desktop` entry and the icons.

Options: `--dir PATH` (default `~/.local/share/boardline`), `--no-deps` (skip
system packages), `--no-desktop` (skip launcher and desktop entry), `--help`.
On NixOS, `adb`, `tmux` and `curl` must be available (for example via
`nix-shell -p android-tools tmux curl`).

On connect, Boardline stops any other scrcpy server on the phone (including
one started by the user's own scrcpy) and removes stale
`/data/local/tmp/chess-*.jar` files and `localabstract:scrcpy_` adb forwards,
so only its own scrcpy 5.1 server runs during a session.

## Requirements

- Linux with Python 3.10+, `tmux`, `curl`; `uv` is used when available,
  otherwise `python3 -m venv` and `pip`; for NixOS `runtime.nix` provides
  Stockfish, PyQt6 and the scrcpy 5.1 server. `Konsole`, `qdbus` and KWin are
  used when present to open and tile the desktop windows.
- An Android phone with USB debugging authorised. Boardline uses an ADB
  forward and starts the scrcpy server itself; only USB devices are used.
- `engines/stockfish19` with `engines/nn-f12a5c2e781c.nnue` (a Stockfish
  master build, dev-20261221-358d1948). `engines/stockfish19-sf19` and
  `nn-1a298aa575a0.nnue` are the Stockfish 19 release build and net. Set
  `STOCKFISH`/`EVALFILE` or `--engine PATH` to use another UCI engine.
- Fontconfig with DejaVu Sans (demo board rendering and tests).

## Setup

```
./run --demo          # first run builds .runtime (NixOS) and .venv
```

On non-NixOS systems `./run` installs the Python requirements and PyQt6 in
`.venv` using `uv` when available and `pip` otherwise. `bin/boardline-cli`
expects `.runtime` and `.venv` to exist (run `./run` once or use
`./install.sh`). Dependencies are listed in `requirements.txt`.

## Headless CLI

```
bin/boardline-cli [--demo] [--side auto|white|black] [--time SECONDS]
                  [--engine PATH] [--session NAME] [--socket PATH]
                  [--no-viewer] [--no-terminal]
```

Without `--demo` it connects to the USB phone (`ANDROID_SERIAL` selects the
device when several are attached). The tmux session `boardline` has three
panes in window `main`: `mirror` (worker/scrcpy), `control` (state machine,
Stockfish, keys) and `status` (live status); the control log is written to
`/tmp/boardline-<uid>.sock.log`. With a
display it also opens the viewer window (`viewer.py`) and, when stdout is not
a terminal (desktop launcher), a Konsole attached to the session, then tiles
both windows left/right via KWin scripting.

Defaults: side `auto`, think time 8 s. The installed KDE entry
(`~/.local/share/applications/boardline.desktop`) runs
`bin/boardline-cli --side auto --time 3`.

A closed terminal window leaves the tmux session behind. On the next launch
the script checks whether the worker and control processes on the socket are
still alive: a live session is reused (viewer and terminal reopened), a stale
one is killed and rebuilt.

Control pane keys:

- `p` play the suggested move, `a` toggle autoplay, `f` Find board, `r` reset
  and clear the match, `q` quit.
- Left/right arrow decrease/increase think time by 0.5 s (range 0.2-120 s).
  The new value applies to the next analysis; status shows `think: X s`.

The same actions can be written one per line to the command file
(`/tmp/boardline-<uid>.sock.cmd`): `p`, `a`, `f`, `r`, `q`, `time <seconds>`,
`+`, `-`, `fen <FEN>`, `side white|black`, `whole on|off`.

Side handling:

- `--side auto` (default) detects the side at the bottom from the board.
  Calibration builds piece sprites from the opening position; a mid-game
  start resyncs from sprites cached earlier for the current board theme.
  When the phone shows a new game (a fresh legal opening) while the tracked
  match cannot explain it, control resets and recalibrates automatically.
- `--side white` or `--side black` fixes the side for the session.
- The side at the bottom is never flipped by periodic geometry checks.

Promotions are tapped manually on the phone. When Stockfish suggests a
promotion the viewer draws a gold arrow to the promotion square and a ring
around it, with a banner naming the piece; choosing a different piece than
the suggested queen is still accepted. Taps are refused when the frame no
longer matches the tracked position, board box or theme.

## Qt window

```
./run [--demo] [--side white|black] [--time 0.75] [--engine PATH]
      [--mode stockfish|ai] [--model provider/model] [--fen FEN]
```

`./run --demo` opens a simulated board instead of the phone. In the desktop
window: Connect/Disconnect Android, Find board, Reset and drag across the
board corners to calibrate, Set FEN to start or resync mid-game, Whole screen
to allow touches outside the board, Space to play one move, A for autoplay,
F to switch sides, Esc to disconnect. The output pane shows recognition,
FEN, engine depths/scores and AI requests.

AI mode runs `opencode run --archived --format json` in an empty temporary
directory with the FEN and legal moves; no screen images are sent. Default
model is `opencode/deepseek-v4.1-flash-free`. Illegal moves and CLI errors
pause autoplay.

## Architecture

- `board.py`: board box/side detection, tile analysis, `Reader` sprites and
  reading, `recover()` iterative-deepening recovery of missed moves.
- `game.py`: `Match` tracks the live board, explains unexpected placements
  (successor, one misread square, recovery path, alternate promotion),
  sends moves and updates status; `Demo` renders a practice board.
- `core.py`: headless `Session` (match, stale flow, geometry checks, Find,
  Set FEN, touch filtering, autoplay, snapshots).
- `workers/mirror_worker.py`: scrcpy mirror/recognition process; publishes
  raw RGB frames to a 3-slot seqlock ring in `/dev/shm` and answers JSON
  commands over `<socket>`.
- `workers/control.py`: engine and move logic, command file, keys, status
  and state publication.
- `viewer.py`: read-only PyQt6 viewer (phone frame, outline, arrows,
  banners). `frame_ring.py` implements the shared-memory ring.
- `mirror.py`: scrcpy protocol client (H.264 decode, touch messages).
- `players.py`: Stockfish and OpenCode move sources.
- `main.py`: Qt window; `checks.py`: acceptance checks (`./run --test`).

The worker socket speaks JSON lines: events `board`, `unreadable`,
`geometry`, `state`, `frame`, `error`, `ready`; commands `play` (touch
points, with the controller's expected placement), `pointer`, `find`,
`set_fen`, `calibrate`, `reset`, `geometry`, `ping`, `shutdown`. State is
pushed to the viewer every 50 ms and also written to
`/tmp/boardline-<uid>.state.json` for debugging.

### Recognition and themes

`Reader` learns 12 piece templates from a calibrated opening and records
the board theme (median light/dark square colours and the neutral-piece
flag). Sprites are stored per socket (`<socket>.sprites.npz`) and per theme
(`~/.cache/boardline/sprites-<hash>.npz`). Loading sprites for the opposite
orientation rotates the stored templates and labels 180 degrees, and a
mid-game resync derives the side from the live board first. If the live
square colours do not match the cached theme, reading is refused with the
"Theme mismatch" message until the board is calibrated once for that theme.

Geometry checks tolerate single noisy frames (overlays, highlights,
animations) before declaring the board lost, and a theme mismatch is ignored
while the reader can still read the position.

## Tests

```
./run --test
```

runs the acceptance checks in `checks.py` (portrait calibration, both
orientations and special moves, engine/touch/H.264, Qt window, CLI request
handling, coach badge tolerance, recovery). It uses the offscreen Qt
platform and the configured engine.

Standalone regressions (no phone needed):

```
export LD_LIBRARY_PATH="$PWD/.runtime/lib" PYTHONPATH="$PWD"
.venv/bin/python tests/test_cli.py
.venv/bin/python tests/test_match_recovery.py
.venv/bin/python tests/test_play_guard.py
.venv/bin/python tests/test_time_adjust.py
.venv/bin/python tests/test_sides.py
.venv/bin/python tests/test_socket_backpressure.py
```

## Known limitations

- Standard 2D portrait board, tap-to-move, no move confirmation prompt, no
  board rotation during a game. Chess960 is unsupported. Avoid animated
  boards, 3D themes and low-contrast piece sets.
- Think time is fixed per analysis (adjustable with the arrow keys); game
  clocks are not read.
- A rejected tap is not retried automatically; the match goes stale and
  needs Find board (`f`), Set FEN or reset.
- Themes are cached per square colour signature; switching theme or piece
  set requires one calibration for the new look.
- The viewer and window tiling are Linux/KDE specific; without `qdbus` the
  windows are not tiled automatically.

## References

- [scrcpy](https://github.com/Genymobile/scrcpy) protocol and server
  ([4.0 develop doc](https://github.com/Genymobile/scrcpy/blob/v4.0/doc/develop.md),
  [stream framing](https://github.com/Genymobile/scrcpy/blob/v4.0/server/src/main/java/com/genymobile/scrcpy/device/Streamer.java),
  [touch messages](https://github.com/Genymobile/scrcpy/blob/v4.0/app/src/control_msg.c)).
- [python-chess](https://github.com/niklasf/python-chess) for move legality,
  FEN/SAN and UCI communication with
  [Stockfish](https://github.com/official-stockfish/Stockfish).
- [ezchess](https://github.com/Erennkrb/ezchess),
  [Chess-Bot](https://github.com/theanshumaangupta/Chess-Bot),
  [ChessboardDetect](https://github.com/Elucidation/ChessboardDetect): prior
  work on Android overlays, sprite readers and board detection.

## Licensing

Boardline is licensed under the [GNU General Public License v3.0 or later](LICENSE)
(`GPL-3.0-or-later`). Third-party components keep their own licenses:
Stockfish is GPL-3.0-or-later, python-chess is GPL-3.0-or-later, scrcpy is
Apache-2.0, and PyQt6 is GPL-3.0 (or commercial).
