import json
import uuid
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import websocket


DISCOVERY_PATH = (
    Path.home()
    / ".qwen-live-harness"
    / "run"
    / "daemon.json"
)

# 读取本地 Daemon 连接信息
with open(DISCOVERY_PATH, "r", encoding="utf-8") as f:
    discovery = json.load(f)

parsed = urlsplit(discovery["url"])

if parsed.hostname not in ("127.0.0.1", "localhost", "::1"):
    raise RuntimeError("Daemon must be local")

WS_URL = urlunsplit((
    "wss" if parsed.scheme in ("https", "wss") else "ws",
    parsed.netloc,
    "/live/host",
    "",
    "",
))

headers = {
    "Authorization": f"Bearer {discovery['token']}",
    "X-Qwen-Live-Harness-Nonce": discovery["instanceNonce"],
}

hello = {
    "type": "host.hello",
    "protocolVersion": 9,
    "hostVersion": "1.0.0",
    "bundleId": "com.alibaba.qwen-live-harness.host",
    "instanceNonce": uuid.uuid4().hex,
    "displayCaptureV1": True,

    "permissions": {
        "microphone": "not_determined",
        "camera": "not_determined",
        "accessibility": "not_determined",
        "screenRecording": "granted",
    },

    "selfChecks": {
        "audioInput": False,
        "audioOutput": False,
        "globalShortcut": False,
        "appshot": False,
    },
}


def send(ws, message):
    ws.send(json.dumps(message))


def on_open(ws):
    print("[CONNECTED] Daemon WebSocket")
    send(ws, hello)
    print("[SENT] host.hello")


def on_message(ws, message):

    if isinstance(message, bytes):
        print("[AUDIO]", len(message), "bytes")
        return

    data = json.loads(message)
    msg_type = data.get("type")

    if msg_type == "host.ping":
        send(ws, {
            "type": "host.pong",
            "pingId": data["pingId"],
        })

    elif msg_type in ("host.welcome", "host.state"):
        print("\n[RECEIVED]", msg_type)

        for key in ("epoch", "protocolVersion",
                    "visualInput", "status"):
            if key in data:
                print(
                    key,
                    json.dumps(
                        data[key],
                        ensure_ascii=False,
                        indent=2,
                    ),
                )

    else:
        print("[RECEIVED]", msg_type)


def on_error(ws, error):
    print("[ERROR]", error)


def on_close(ws, code, message):
    print("[CLOSED]", code, message)


if __name__ == "__main__":

    print("Connecting to:", WS_URL)

    ws = websocket.WebSocketApp(
        WS_URL,
        header=headers,
        on_open=on_open,
        on_message=on_message,
        on_error=on_error,
        on_close=on_close,
    )

    try:
        ws.run_forever(suppress_origin=True)
    except KeyboardInterrupt:
        ws.close()