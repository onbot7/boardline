"""Boardline move sources: the OpenCode AI coach and local Stockfish.

    ai_move(board, model, log)              one move plus coaching tip via CLI
    choose(board, engine, seconds, model, log)   dispatch to AI or engine
"""

import json
import subprocess
import tempfile
import time

import chess.engine

#: Default OpenCode model, overridable from the UI combo box.
MODEL = 'opencode/deepseek-v4.1-flash-free'
#: CLI invocation prefix; the prompt itself is the final argument.
CLI = ['opencode', 'run', '--archived', '--format', 'json']
CLI_TIMEOUT = 45


def _run_cli(model, prompt, log):
    """Run the OpenCode CLI and return its parsed JSON event stream."""
    log(f'OpenCode CLI / {model}\n{prompt}')
    command = [*CLI, '--model', model, prompt]
    try:
        with tempfile.TemporaryDirectory(prefix='boardline-') as workspace:
            result = subprocess.run(command, cwd=workspace, stdin=subprocess.DEVNULL,
                                    capture_output=True, text=True, timeout=CLI_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f'OpenCode timed out after {CLI_TIMEOUT} seconds.') from None
    except OSError:
        raise RuntimeError('Could not start OpenCode. Check that opencode is on PATH.') from None
    if result.returncode:
        raise RuntimeError(f'OpenCode exited with code {result.returncode}. Check `opencode models`.')
    events = []
    for line in result.stdout.splitlines():
        if not line.strip():
            continue
        try:
            events.append(json.loads(line))
        except ValueError:
            raise RuntimeError('Unexpected OpenCode output. Check the CLI version.') from None
    return events


def ai_move(board, model, log):
    """Ask the OpenCode model for a legal move plus a coaching tip.

    Raises RuntimeError on any CLI failure and on illegal or ambiguous
    answers; nothing is ever sent to the board unvalidated.
    """
    legal = {move.uci(): move for move in board.legal_moves}
    prompt = (
        'Chess exercise. Do not use tools or access files. '
        'Choose one strong legal chess move. Return the UCI move alone on line one, '
        'then a short coaching tip about the move on line two.\n'
        f'FEN: {board.fen()}\nLegal moves: {" ".join(legal)}'
    )
    events = _run_cli(model, prompt, log)
    parts = []
    for event in events:
        part = event.get('part') or {}
        if event.get('type') == 'error':
            raise RuntimeError('OpenCode request failed. Check the model and CLI connection.')
        if event.get('type') == 'text':
            parts.append(part['text'])
        if event.get('type') == 'step_finish':
            usage = part.get('tokens') or {}
            if 'input' in usage and 'output' in usage:
                log(f"Tokens: {usage['input']} in, {usage['output']} out")
    answer = '\n'.join(parts).strip()
    if not answer:
        raise RuntimeError('OpenCode returned no answer.')
    log('AI answer:\n' + answer)
    first = answer.strip().partition('\n')[0].strip(' `*').lower()
    if first not in legal:
        raise RuntimeError('Invalid or ambiguous AI move. No move sent.')
    return legal[first]


def choose(board, engine, seconds, model, log):
    """Return a legal move from the AI coach or local Stockfish."""
    start = time.monotonic()
    if model:
        move = ai_move(board, model, log)
    else:
        log(f"Stockfish / {seconds:.2f} s\nFEN: {board.fen()}")
        with engine.analysis(board, chess.engine.Limit(time=seconds)) as analysis:
            for info in analysis:
                if 'pv' in info and 'score' in info:
                    score = info['score'].white()
                    variation = board.variation_san(info['pv'])
                    log(f"Depth {info.get('depth', '?')}  White score {score} cp  {variation}")
            move = analysis.wait().move
    if move not in board.legal_moves:
        raise RuntimeError('No legal move returned.')
    log(f'{board.san(move)} ({move.uci()}) validated in {time.monotonic()-start:.2f} s')
    return move
