import io
import json
import subprocess
import struct
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import patch

import av
import chess.engine
from PIL import Image, ImageDraw

from board import Reader, detect_board, position, successors
from mirror import frames, touch
from players import ai_move, MODEL


def check(engine_path):
    from main import Window, QApplication, box_moved
    from game import Demo, Match, practice_image
    from PyQt6.QtCore import QTimer
    app = QApplication([])
    for colors, width in [(('#ebecd0','#739552'),720),(('#f0d9b5','#b58863'),688)]:
        for move in ('e4','Nf3'):
            start = chess.Board()
            start.push_san(move)
            screen = Image.new('RGB',(720,1440),'#222222')
            screen.paste(practice_image(start,False,colors).resize((width,width)),((720-width)//2,330))
            reader = Reader(screen,detect_board(screen),False)
            assert reader.opening.fen() == start.fen()
    print('Portrait calibration and Black opening recovery passed')
    board = chess.Board()
    for white in (True, False):
        board.reset()
        reader = Reader(practice_image(board,white),(0,0,640,640),white)
        for san in 'e4 e5 Nf3 Nc6 Bb5 a6 Bxc6 dxc6 O-O'.split():
            possible = dict(successors(board))
            move = board.push_san(san)
            seen = reader.read(practice_image(board,white))
            assert seen == position(board), (white,san,seen,position(board))
            assert possible[seen] == (move,)
        assert reader.read(Image.new('RGB',(640,640))) != position(board)
        for piece in 'kqrbnpKQRBNP':
            sample = chess.Board.empty()
            for sq in (chess.D4, chess.E4):
                sample.set_piece_at(sq,chess.Piece.from_symbol(piece))
            assert reader.read(practice_image(sample,white)) == position(sample), piece
    print('Both orientations, captures, castling and highlights passed')

    device = Demo(True)
    writer = av.CodecContext.create('libx264','w')
    writer.width = writer.height = 640
    writer.pix_fmt = 'yuv420p'
    writer.options = {'tune':'zerolatency','crf':'18'}
    packets = writer.encode(av.VideoFrame.from_image(device.image)) + writer.encode(None)
    data = b'h264'+struct.pack('>III',1<<31,640,640)
    for packet in packets:
        data += struct.pack('>QI',1<<61,packet.size)+bytes(packet)
    image = next(frames(io.BytesIO(data)))
    match = Match(Reader(image,(0,0,640,640),True),True)
    assert struct.unpack('>BBQiiHHHII',touch(0,(360,520),image.size)) == (2,0,0,360,520,640,640,65535,0,0)
    with chess.engine.SimpleEngine.popen_uci(engine_path) as engine:
        for ply in range(0,12,2):
            match.observe(device.image,ply)
            match.observe(device.image,ply+.5)
            assert match.ready, (ply,match.status)
            match.suggestion = engine.play(match.board,chess.engine.Limit(time=.08)).move
            match.send(device,ply+.6)
            assert match.pending and match.pending == device.board.peek()
            match.send(device,ply+.7)
            assert len(device.board.move_stack) == ply+1
            device.move(engine.play(device.board,chess.engine.Limit(time=.08)).move)
        match.observe(device.image,13)
        match.observe(device.image,14)
        assert device.board.fen() == match.board.fen()
        print(engine.id['name'], '12 plies, H.264 decoding, touch format and fast replies passed')
        args = SimpleNamespace(side='black',time=.1,mode='stockfish',demo=True,model=MODEL)
        with ThreadPoolExecutor(1) as pool:
            window = Window(engine,pool,args)
            window.show()
            window.auto.click()
            timeout = time.monotonic()+12
            def stop():
                if len(window.device.board.move_stack)>=4 or time.monotonic()>timeout:
                    window.close()
            timer = QTimer()
            timer.timeout.connect(stop)
            timer.start(100)
            app.exec()
            timer.stop()
            assert len(window.device.board.move_stack)>=4
            assert 'Depth' in window.log.toPlainText()
            print('Qt desktop UI and Black autoplay passed')
            def reply(text):
                events = [{'type':'step_start','sessionID':'hidden-id'},
                          {'type':'text','part':{'text':text}},
                          {'type':'step_finish','part':{'tokens':{'input':42,'output':12}}}]
                return subprocess.CompletedProcess([],0,'\n'.join(map(json.dumps,events)))
            with patch('players.subprocess.run') as cli:
                cli.return_value = reply('e2e5')
                try:
                    ai_move(chess.Board(),MODEL,lambda _:None)
                except RuntimeError as error:
                    assert 'Invalid' in str(error)
                else:
                    raise AssertionError('illegal move accepted')
                cli.return_value = reply('e2e4\nControls the center.')
                args.side, args.mode = 'white','ai'
                ai = Window(engine,pool,args)
                ai.show()
                QTimer.singleShot(1500,ai.close)
                app.exec()
                assert ai.match.suggestion == chess.Move.from_uci('e2e4')
                assert 'Controls the center.' in ai.log.toPlainText()
                assert 'hidden-id' not in ai.log.toPlainText()
                assert '42 in, 12 out' in ai.log.toPlainText()
                assert cli.call_count == 2
                assert cli.call_args.args[0][:2] == ['opencode','run']
                print('Mock CLI request, output pane and illegal move rejection passed')

    # --- GUI safety, FEN history and board-confined touch tests ---
    from types import SimpleNamespace as NS
    start = chess.Board('r1bqkbnr/pppp1ppp/2n5/4p3/1P6/N7/PBPPPPPP/R2QKBNR b KQkq - 4 3')
    img = practice_image(start, False)
    reader = Reader(img, (0, 0, 640, 640), False, board=start)
    match = Match(reader, False)
    match.board.push_san('Nf6')
    match.board.push_san('h3')
    assert match.history_san() == '3... Nf6 4. h3', match.history_san()

    class FakeDevice:
        error = None
        version = 'test'
        def __init__(self, image):
            self.image = image
            self.points = []
            self.drag = False
        def pointer(self, action, point, size):
            self.points.append(('pointer', action, point))
        def play(self, points, size):
            self.points.append(('play', tuple(points)))
        def move(self, move):
            pass

    def screen(board, white, y):
        im = Image.new('RGB', (720, 1440), '#222222')
        im.paste(practice_image(board, white).resize((640, 640)), (40, y))
        return im

    class FakeSession:
        def __exit__(self, *args):
            return False

    board = chess.Board()
    frame = screen(board, True, 330)
    box = detect_board(frame)
    win = Window(engine, pool, NS(side='white', time=.1, mode='stockfish', demo=True, model=MODEL))
    win.timer.stop()
    win.session = FakeSession()
    win.device = FakeDevice(frame)
    win.control.setChecked(True)
    win.match = Match(Reader(frame, box, True, board=board), True)
    win.stale = False
    win.detect = False
    win.next_check = 0
    win.whole.setChecked(False)
    assert not win.whole.isChecked()

    # Find board keeps the existing match.
    old_match = win.match
    assert win.find_in_image(frame)
    assert win.match is old_match and not win.stale

    # Click outside the calibrated board is ignored by default.
    win.last_outside = 0
    win.forward_touch(0, (5, 5), frame.size)
    assert not win.device.points, win.device.points
    assert 'Click outside board ignored' in win.log.toPlainText()
    x, y, r, b = win.match.reader.box
    inside = ((x + r) // 2, (y + b) // 2)
    win.forward_touch(0, inside, frame.size)
    assert win.device.points and win.device.points[-1][1] == 0
    win.view.pressed = None

    # Whole screen is an explicit opt-in.
    win.device.points.clear()
    win.last_outside = 0
    win.whole.setChecked(True)
    win.forward_touch(0, (5, 5), frame.size)
    assert win.device.points and win.device.points[-1][2] == (5, 5)
    win.view.pressed = None
    win.whole.setChecked(False)

    # Board box moved: autoplay pauses and known-board reader recalibrates.
    win.match.suggestion = chess.Move.from_uci('e2e4')
    win.match.ready = win.match.auto = True
    win.device.image = screen(board, True, 420)
    new_box = detect_board(win.device.image)
    assert box_moved(win.match.reader.box, new_box)
    assert win.check_geometry(win.device.image)
    assert not win.match.auto and not win.auto.isChecked()
    assert not box_moved(win.match.reader.box, new_box)
    assert win.match.suggestion is None

    # Side flipped: stale suggestion cleared and reader reoriented.
    win.match.suggestion = chess.Move.from_uci('e2e4')
    win.match.ready = win.match.auto = True
    win.device.image = screen(board, False, 420)
    assert win.check_geometry(win.device.image)
    assert not win.match.auto and win.match.reader.white is False
    assert win.match.suggestion is None

    # Position changed without a known FEN path: stale, no touches sent.
    moved = chess.Board()
    moved.push_san('e4')
    win.device.image = screen(moved, True, 420)
    win.match.suggestion = chess.Move.from_uci('e7e5')
    win.match.ready = win.match.auto = True
    win.device.points.clear()
    win.play.setEnabled(True)
    win.send()
    assert win.stale, win.status.text()
    assert 'Board changed' in win.status.text()
    assert not win.match.auto and not win.match.suggestion
    assert not win.device.points
    win.next_check = 0
    win.tick()
    assert not win.match.auto and not win.auto.isChecked()
    assert not win.device.points

    # Set FEN restores tracking from a mid-game position and Control stays on.
    fen = moved.fen()
    assert win.set_fen(fen)
    assert not win.stale and win.match.board.fen() == fen
    assert win.control.isChecked() and not win.whole.isChecked()
    win.reset()
    assert win.control.isChecked() and not win.whole.isChecked()
    win.close()

    # Coach badge on a piece corner: standard error fails, robust fallback reads it.
    start_board = chess.Board()
    base_reader = Reader(practice_image(start_board, True), (0, 0, 640, 640), True)
    messy = start_board.copy()
    for san in 'e4 e5 Nf3 Nc6 Bb5 a6 Bxc6 dxc6 O-O'.split():
        messy.push_san(san)
    overlay = practice_image(messy, True).copy()
    draw = ImageDraw.Draw(overlay)
    cx, cy = 440 + 20, 440 - 20
    draw.ellipse((cx-25, cy-25, cx+25, cy+25), fill=(110, 190, 90))
    draw.rectangle((cx-8, cy-12, cx+6, cy+5), fill=(245, 245, 245))
    assert base_reader.read(overlay) == position(messy)

    # One misread square against a legal successor is tolerated.
    m = Match(base_reader, True)
    after_e4 = chess.Board()
    after_e4.push_san('e4')
    altered = list(position(after_e4))
    altered[chess.E4] = 'N'
    m.reader.read = lambda image: ''.join(altered)
    m.observe(overlay, 0)
    m.observe(overlay, 1)
    assert m.board.peek().uci() == 'e2e4', m.board.fen()

    # Short unobserved legal sequences are recovered automatically.
    m = Match(base_reader, True)
    ahead = chess.Board()
    for san in 'e4 e5 Nf3'.split():
        ahead.push_san(san)
    m.reader.read = lambda image: position(ahead)
    m.observe(overlay, 0)
    m.observe(overlay, 1)
    assert position(m.board) == position(ahead), m.board.fen()
    assert len(m.board.move_stack) == 3
    print('Coach badge fallback, one-square tolerance and short recovery passed')
