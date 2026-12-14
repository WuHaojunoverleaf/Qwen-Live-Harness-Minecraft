import time
import threading

import cv2
import win32gui
import win32process

from windows_capture import (
    WindowsCapture,
    Frame,
    InternalCaptureControl,
)

# Minecraft 进程 ID
TARGET_PID = 34568

# 最新画面
latest_frame = None
frame_lock = threading.Lock()
frame_count = 0
closed = threading.Event()

def find_minecraft_window():
    windows = []

    def callback(hwnd, _):
        if not win32gui.IsWindowVisible(hwnd):
            return

        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        title = win32gui.GetWindowText(hwnd)

        if pid == TARGET_PID and "Minecraft" in title:
            windows.append((hwnd, title))

    win32gui.EnumWindows(callback, None)

    if len(windows) != 1:
        raise RuntimeError(
            f"无法唯一定位 Minecraft 窗口: {windows}"
        )

    return windows[0]

hwnd, title = find_minecraft_window()

print(f"Minecraft PID: {TARGET_PID}")
print(f"Window HWND: {hwnd}")
print(f"Window title: {title}")

# 仅捕获指定 Minecraft 窗口
capture = WindowsCapture(
    cursor_capture=False,
    window_hwnd=hwnd,
)

@capture.event
def on_frame_arrived(
    frame: Frame,
    capture_control: InternalCaptureControl,
):
    global latest_frame, frame_count

    image = frame.convert_to_bgr().frame_buffer.copy()

    with frame_lock:
        latest_frame = image
        frame_count += 1

@capture.event
def on_closed():
    print("Minecraft capture closed.")
    closed.set()

def main():
    control = capture.start_free_threaded()

    print("Minecraft capture started.")
    print("Press Q in preview window to exit.")

    last_time = time.monotonic()
    last_count = 0

    try:
        while not closed.is_set() and not control.is_finished():

            with frame_lock:
                image = latest_frame
                count = frame_count

            if image is not None:
                preview = cv2.resize(image, (960, 540))
                cv2.imshow("MC Capture Preview", preview)

            now = time.monotonic()

            if now - last_time >= 1.0:
                fps = (count - last_count) / (now - last_time)

                if image is not None:
                    h, w = image.shape[:2]

                    print(
                        f"Frames: {count} | "
                        f"FPS: {fps:.1f} | "
                        f"Resolution: {w}x{h}"
                    )

                last_time = now
                last_count = count

            if cv2.waitKey(1) & 0xFF == ord("q"):
                break

            time.sleep(0.01)

    except KeyboardInterrupt:
        pass

    finally:
        if not control.is_finished():
            control.stop()
            control.wait()

        cv2.destroyAllWindows()
        print("Capture stopped.")

if __name__ == "__main__":
    main()