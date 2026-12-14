"""Experimental Windows Minecraft Host for Qwen Live Harness protocol v9."""
import argparse
import base64
import json
import queue
import struct
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import cv2
import sounddevice as sd
import websocket
import win32gui
import win32process
from pynput import keyboard
from windows_capture import WindowsCapture, Frame, InternalCaptureControl

DISPLAY_ID = str(uuid.uuid5(uuid.NAMESPACE_URL, 'minecraft-window-host-v9'))
ACTIVE = {'listening', 'thinking', 'speaking'}
PERMISSIONS = {'camera': 'not_determined', 'accessibility': 'not_determined',
               'screenRecording': 'granted'}


def find_window(pid):
    found = []
    def cb(hwnd, _):
        title = win32gui.GetWindowText(hwnd)
        _, process = win32process.GetWindowThreadProcessId(hwnd)
        if win32gui.IsWindowVisible(hwnd) and 'Minecraft' in title and '1.21.1' in title and (pid is None or pid == process):
            found.append((hwnd, title, process))
    win32gui.EnumWindows(cb, None)
    if len(found) != 1:
        raise RuntimeError(f'Expected one Minecraft window; found {found}. Use --pid if needed.')
    return found[0]


class Host:
    def __init__(self, hwnd, title, text_only=True):
        self.hwnd, self.title = hwnd, title
        self.text_only = text_only
        self.stop = threading.Event()
        self.frame_lock = threading.Lock()
        self.frame = None
        self.frame_time = 0
        self.state_lock = threading.Lock()
        self.send_lock = threading.Lock()
        self.epoch, self.status, self.visual = 0, {}, {}
        self.generation = 0
        self.audio_queue = queue.Queue(maxsize=512)
        self.playing = threading.Event()
        self.ws = None
        self.ready = False
        self.last_status = None
        self.last_caption = None
        self.last_transcript = None
        self.frame_sent = 0
        self.last_toggle = 0
        self.capture = WindowsCapture(cursor_capture=False, window_hwnd=hwnd)
        @self.capture.event
        def on_frame_arrived(frame: Frame, capture_control: InternalCaptureControl):
            with self.frame_lock:
                self.frame = frame.convert_to_bgr().frame_buffer.copy()
                self.frame_time = time.monotonic()
        @self.capture.event
        def on_closed():
            print('[CAPTURE] Minecraft closed.', flush=True)
            self.stop.set()
            if self.ws:
                self.ws.close()

    def send(self, data, binary=False):
        with self.send_lock:
            if not self.ws or not self.ws.sock or not self.ws.sock.connected:
                return False
            try:
                if binary:
                    self.ws.send(data, opcode=websocket.ABNF.OPCODE_BINARY)
                else:
                    self.ws.send(json.dumps(data, ensure_ascii=False))
                return True
            except Exception as exc:
                print('[SEND ERROR]', type(exc).__name__, flush=True)
                return False

    def snapshot(self):
        with self.state_lock:
            return self.epoch, dict(self.status), dict(self.visual), self.generation

    def jpeg(self, max_w=1280, max_h=720):
        with self.frame_lock:
            img, captured = self.frame, self.frame_time
        if (img is None or time.monotonic() - captured > 5 or
                not win32gui.IsWindow(self.hwnd) or win32gui.IsIconic(self.hwnd)):
            raise RuntimeError('No fresh Minecraft frame; restore the game window.')
        h, w = img.shape[:2]
        scale = min(1.0, max_w / w, max_h / h)
        img = cv2.resize(img, (max(1, int(w*scale)), max(1, int(h*scale))), interpolation=cv2.INTER_AREA)
        for _ in range(5):
            for quality in (80, 65, 50, 35):
                ok, encoded = cv2.imencode('.jpg', img, [cv2.IMWRITE_JPEG_QUALITY, quality])
                if ok and encoded.nbytes <= 190*1024:
                    h, w = img.shape[:2]
                    return encoded.tobytes(), w, h
            h, w = img.shape[:2]
            img = cv2.resize(img, (max(1, int(w*.75)), max(1, int(h*.75))), interpolation=cv2.INTER_AREA)
        raise RuntimeError('JPEG exceeds protocol limit')

    def toggle(self):
        now = time.monotonic()
        if now - self.last_toggle < .8:
            return
        self.last_toggle = now
        epoch, status, visual, _ = self.snapshot()
        if not self.ready or not status.get('available') or visual.get('mode') != 'live-feed':
            print('[NOT READY]', status.get('blocker'), status.get('state'), flush=True)
            return
        self.send({'type': 'host.action', 'action': 'toggle', 'epoch': epoch})

    def on_open(self, ws):
        print('[CONNECTED]', flush=True)
        self.send({'type': 'host.hello', 'protocolVersion': 9, 'hostVersion': '1.0.0',
                   'bundleId': 'com.alibaba.qwen-live-harness.host',
                   'instanceNonce': uuid.uuid4().hex, 'displayCaptureV1': True,
                   'capabilities': {'outputAudioEndMarkerV1': True},
                   'permissions': {'microphone': 'granted', **PERMISSIONS},
                   'selfChecks': {'audioInput': True, 'audioOutput': True,
                                  'globalShortcut': True, 'appshot': True}})

    def enqueue(self, item):
        try:
            self.audio_queue.put_nowait(item)
        except queue.Full:
            print('[ERROR] Playback queue overflow; closing Host.', flush=True)
            self.stop.set()
            self.ws.close()

    def on_message(self, ws, message):
        if isinstance(message, bytes):
            if len(message) > 16 and (len(message)-16) % 2 == 0:
                epoch, output_id = struct.unpack('>QQ', message[:16])
                current, status, _, gen = self.snapshot()
                if epoch == current and status.get('state') in ACTIVE and not status.get('outputMuted'):
                    self.enqueue(('audio', gen, epoch, output_id, message[16:]))
            return
        data = json.loads(message)
        kind = data.get('type')
        if kind == 'host.ping':
            self.send({'type': 'host.pong', 'pingId': data['pingId']})
        elif kind in ('host.welcome', 'host.state'):
            with self.state_lock:
                new_epoch = data.get('epoch', self.epoch)
                status = data.get('status', self.status)
                if new_epoch != self.epoch or status.get('state') in ('idle','stopping','error','unavailable') and self.status.get('state') in ACTIVE or status.get('outputMuted') and not self.status.get('outputMuted'):
                    self.generation += 1
                self.epoch = new_epoch
                self.status = status
                self.visual = data.get('visualInput', self.visual)
                visual = dict(self.visual)
            summary = (new_epoch, status.get('state'), status.get('available'), status.get('blocker'), visual.get('mode'))
            if summary != self.last_status:
                print(f'[STATE] epoch={new_epoch} state={summary[1]} available={summary[2]} blocker={summary[3]} mode={summary[4]}', flush=True)
                self.last_status = summary
            for key, attr, label in [('caption','last_caption','OMNI'), ('transcript','last_transcript','TRANSCRIPT')]:
                val = status.get(key)
                if val and val != getattr(self, attr):
                    if self.text_only:
                        print(f'[{time.strftime("%H:%M:%S")}] [{label}] {val}', flush=True)
                    else:
                        print(f'[{label}] {val}', flush=True)
                setattr(self, attr, val)
            if kind == 'host.welcome':
                self.ready = True
                if not data.get('capabilities', {}).get('outputAudioEndMarkerV1'):
                    print('[ERROR] Daemon lacks audio end marker capability.', flush=True)
                    self.stop.set(); ws.close(); return
                self.send({'type':'host.visual_settings', 'epoch':new_epoch,
                           'source':'screen', 'mode':'live-feed', 'screenDisplayId':'primary',
                           'permissions':PERMISSIONS, 'appshot':True})
        elif kind == 'host.clear_output':
            with self.state_lock:
                if data['epoch'] == self.epoch:
                    self.generation += 1
        elif kind == 'host.output_audio_finished':
            epoch, _, _, gen = self.snapshot()
            if data['epoch'] == epoch:
                self.enqueue(('end', gen, epoch, data['outputId'], b''))
        elif kind == 'host.capture_visual':
            result = {'type':'host.visual_capture_result','requestId':data['requestId']}
            try:
                if data.get('source') != 'screen' or data.get('screenDisplayId','primary') not in ('primary', DISPLAY_ID):
                    raise RuntimeError('Only the Minecraft virtual screen is supported')
                raw, w, h = self.jpeg(data.get('snapshotWidth') or 1280, data.get('snapshotHeight') or 720)
                result.update(success=True, source='screen', image=base64.b64encode(raw).decode('ascii'),
                              width=w, height=h, appName='Minecraft', windowTitle=self.title, accessibilityText='')
                if data.get('screenScope') == 'display':
                    result.update(screenScope='display', displayId=DISPLAY_ID)
                if data.get('persistAsset', True):
                    folder = Path(__file__).resolve().parent / 'captures'
                    folder.mkdir(exist_ok=True)
                    path = folder / (uuid.uuid4().hex + '.jpg')
                    path.write_bytes(raw)
                    result['screenshotPath'] = str(path)
            except Exception as exc:
                result = {'type':'host.visual_capture_result','requestId':data['requestId'], 'success':False, 'error':str(exc)[:1000]}
            self.send(result)
        elif kind == 'host.set_shortcut':
            self.send({'type':'host.shortcut_result','requestId':data['requestId'],
                       'shortcut':data['shortcut'], 'success':False,
                       'error':'This Windows Host uses fixed Ctrl+Alt+E.'})
        elif kind == 'host.error':
            print('[DAEMON ERROR]', data.get('code'), data.get('message'), flush=True)
        else:
            print('[RECEIVED]', kind, flush=True)

    def mic_worker(self):
        try:
            with sd.RawInputStream(samplerate=16000, channels=1, dtype='int16', blocksize=320) as mic:
                while not self.stop.is_set():
                    chunk, overflow = mic.read(320)
                    epoch, status, _, _ = self.snapshot()
                    if status.get('state') in ACTIVE and not status.get('inputMuted'):
                        # Avoid speaker feedback; no microphone upload while playing (send silence).
                        raw = bytes(len(chunk)) if self.playing.is_set() else bytes(chunk)
                        self.send(struct.pack('>Q', epoch) + raw, binary=True)
        except Exception as exc:
            print('[MIC ERROR]', exc, flush=True); self.stop.set(); self.ws.close()

    def playback_worker(self):
        if self.text_only:
            self.discard_audio_worker()
            return
        stream = None
        current = None
        try:
            while not self.stop.is_set():
                epoch, status, _, gen = self.snapshot()
                if current and (current[:2] != (gen, epoch) or status.get('outputMuted')):
                    stream.abort(); stream.close(); stream = None; current = None; self.playing.clear()
                try:
                    kind, g, ep, oid, pcm = self.audio_queue.get(timeout=.05)
                except queue.Empty:
                    continue
                epoch, status, _, gen = self.snapshot()
                if (g, ep) != (gen, epoch) or status.get('state') not in ACTIVE or status.get('outputMuted'):
                    continue
                key = (g, ep, oid)
                if kind == 'audio':
                    if current != key:
                        if stream is not None:
                            stream.abort(); stream.close()
                        stream = sd.RawOutputStream(samplerate=24000, channels=1, dtype='int16', blocksize=480)
                        stream.start(); current = key; self.playing.set()
                        self.send({'type':'host.playback_started','epoch':ep,'outputId':oid})
                    for i in range(0, len(pcm), 960):
                        if self.stop.is_set() or self.snapshot()[3] != g:
                            break
                        stream.write(pcm[i:i+960])
                elif kind == 'end' and current == key:
                    stream.stop(); stream.close(); stream = None; current = None; self.playing.clear()
                    if self.snapshot()[3] == g:
                        self.send({'type':'host.playback_completed','epoch':ep,'outputId':oid})
        except Exception as exc:
            print('[PLAYBACK ERROR]', exc, flush=True); self.stop.set(); self.ws.close()
        finally:
            if stream is not None:
                stream.abort(); stream.close()
            self.playing.clear()

    def discard_audio_worker(self):
        # Consume audio without real-time playback; preserve v9 output lifecycle.
        current = None
        discarded_bytes = 0
        try:
            while not self.stop.is_set():
                epoch, status, _, gen = self.snapshot()
                if current and (current[:2] != (gen, epoch) or status.get('outputMuted') or status.get('state') not in ACTIVE):
                    current = None
                    discarded_bytes = 0
                try:
                    kind, g, ep, oid, pcm = self.audio_queue.get(timeout=.05)
                except queue.Empty:
                    continue
                epoch, status, _, gen = self.snapshot()
                if (g, ep) != (gen, epoch) or status.get('state') not in ACTIVE or status.get('outputMuted'):
                    continue
                key = (g, ep, oid)
                if kind == 'audio':
                    if current != key:
                        current = key
                        discarded_bytes = 0
                        self.send({'type':'host.playback_started','epoch':ep,'outputId':oid})
                    discarded_bytes += len(pcm)
                elif kind == 'end' and current == key:
                    if self.snapshot()[3] == g:
                        self.send({'type':'host.playback_completed','epoch':ep,'outputId':oid})
                        print(f'[TEXT ONLY] output={oid} audio={discarded_bytes / 48000:.2f}s discarded; pending={self.audio_queue.qsize()}', flush=True)
                    current = None
                    discarded_bytes = 0
        except Exception as exc:
            print('[AUDIO DISCARD ERROR]', exc, flush=True)
            self.stop.set()
            if self.ws:
                self.ws.close()
        finally:
            self.playing.clear()

    def video_worker(self):
        while not self.stop.wait(1.0):
            epoch, status, visual, _ = self.snapshot()
            if status.get('state') not in ACTIVE or visual.get('mode') != 'live-feed':
                continue
            try:
                raw, w, h = self.jpeg(visual.get('liveWidth',1280), visual.get('liveHeight',720))
                if self.send({'type':'host.visual_frame','epoch':epoch, 'source':'screen',
                              'screenScope':'display','displayId':DISPLAY_ID,
                              'image':base64.b64encode(raw).decode('ascii')}):
                    self.frame_sent += 1
                    if self.frame_sent == 1 or self.frame_sent % 5 == 0:
                        print(f'[VIDEO SENT] {self.frame_sent} frames, {w}x{h}', flush=True)
            except Exception as exc:
                print('[VIDEO]', exc, flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--pid', type=int)
    parser.add_argument('--text-only', action=argparse.BooleanOptionalAction, default=True, help='Display captions; consume audio without playing it (default: enabled)')
    args = parser.parse_args()
    hwnd, title, pid = find_window(args.pid)
    print(f'[WINDOW] PID={pid} HWND={hwnd} {title}', flush=True)
    discovery = json.loads((Path.home()/'.qwen-live-harness'/'run'/'daemon.json').read_text(encoding='utf-8'))
    u = urlsplit(discovery['url'])
    if u.hostname not in ('127.0.0.1','localhost','::1'):
        raise RuntimeError('Refusing non-local Daemon')
    if discovery.get('protocolVersion') != 9:
        raise RuntimeError('Expected Host protocol v9')
    url = urlunsplit(('wss' if u.scheme in ('https','wss') else 'ws',u.netloc,'/live/host','',''))
    with sd.RawInputStream(samplerate=16000,channels=1,dtype='int16',blocksize=320) as test:
        test.read(320)
    with sd.RawOutputStream(samplerate=24000,channels=1,dtype='int16',blocksize=480) as test:
        test.write(bytes(960))
    host = Host(hwnd,title,text_only=args.text_only)
    if args.text_only:
        print('[TEXT ONLY] Speaker playback disabled; cloud audio generation may still be active.', flush=True)
    capture_control = host.capture.start_free_threaded()
    hotkey = keyboard.GlobalHotKeys({'<ctrl>+<alt>+e':host.toggle})
    threads = []
    try:
        for _ in range(50):
            if host.frame is not None:
                break
            time.sleep(.1)
        host.jpeg()
        hotkey.start(); hotkey.wait()
        host.ws = websocket.WebSocketApp(url,
            header={'Authorization':f"Bearer {discovery['token']}", 'X-Qwen-Live-Harness-Nonce':discovery['instanceNonce']},
            on_open=host.on_open, on_message=host.on_message,
            on_error=lambda ws, e: print('[WS ERROR]', type(e).__name__, flush=True),
            on_close=lambda ws, code, msg: (host.stop.set(), print('[CLOSED]',code,msg,flush=True)))
        for worker in (host.mic_worker, host.playback_worker, host.video_worker):
            t=threading.Thread(target=worker,daemon=True); t.start(); threads.append(t)
        print('[LOCAL CHECKS OK] Ctrl+Alt+E starts/stops; Ctrl+C exits.', flush=True)
        print('[PRIVACY] Active calls send Minecraft frames and microphone audio to the configured model.', flush=True)
        host.ws.run_forever(suppress_origin=True)
    except KeyboardInterrupt:
        pass
    finally:
        host.stop.set()
        if host.ws: host.ws.close()
        hotkey.stop()
        if not capture_control.is_finished():
            capture_control.stop(); capture_control.wait()
        for t in threads: t.join(timeout=2)
        print('[EXIT]', flush=True)

if __name__ == '__main__':
    main()
