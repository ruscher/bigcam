"""DSLR controls and preview timing, with a stand-in gphoto2 that owns the camera exclusively."""
import json
import os
import subprocess
import threading
import time

import pytest

from constants import BackendType, ControlCategory, ControlType
from core.backends.gphoto2_backend import GPhoto2Backend
from core.camera_backend import CameraControl, CameraInfo
from core.gphoto_session import GPhotoSession

PORT = "usb:001,002"
COMPENSATION = "/main/capturesettings/exposurecompensation"
ISO = "/main/imgsettings/iso"

FAKE_GPHOTO2 = '''#!/usr/bin/env python3
import fcntl, json, os, sys, time
root = os.environ["FAKE_CAMERA"]
usb = open(root + "/usb", "w")
try:
    fcntl.flock(usb, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    sys.exit("Could not claim the USB device")
if "--capture-movie" in sys.argv:
    frame = open(root + "/frame.jpg", "rb").read()
    while True:
        os.write(1, frame)
        time.sleep(1 / 17)
if "--filename" in sys.argv:
    open(sys.argv[sys.argv.index("--filename") + 1], "w").write("photo")
settings = json.load(open(root + "/settings.json"))
for option, path in zip(sys.argv, sys.argv[1:]):
    if option == "--get-config":
        print(f"Label: {path}\\nReadonly: 0\\nType: RADIO\\nCurrent: {settings[path]}\\nEND")
status = 0
with open(root + "/written", "a") as log:
    for option, value in zip(sys.argv, sys.argv[1:]):
        if option.startswith("--set-config"):
            print(option, value, file=log)
            path, _, new = value.partition("=")
            status = new == "rejected"
            if not status:
                settings[path] = new
json.dump(settings, open(root + "/settings.json", "w"))
sys.exit(status)  # Like gphoto2, only the last option decides.
'''


@pytest.fixture
def camera_dir(tmp_path, monkeypatch):
    tools = tmp_path / "bin"
    tools.mkdir()
    fake = tools / "gphoto2"
    fake.write_text(FAKE_GPHOTO2, encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}:{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_CAMERA", str(tmp_path))
    settings = {COMPENSATION: "0", ISO: "Auto"}
    (tmp_path / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=s=1056x704",
                    "-frames:v", "1", str(tmp_path / "frame.jpg")], check=True, timeout=20)
    return tmp_path


@pytest.fixture
def camera():
    return CameraInfo("gphoto2:" + PORT, "DSLR", BackendType.GPHOTO2, PORT, extra={"port": PORT})


@pytest.fixture
def streaming(camera_dir, monkeypatch):
    backend = GPhoto2Backend()
    session = GPhotoSession(PORT, 45871)
    monkeypatch.setattr(GPhoto2Backend, "_active_streams", {PORT: {"session": session}})
    assert session.start()
    deadline = time.monotonic() + 5
    while not (camera_dir / "usb").exists():
        assert time.monotonic() < deadline, "the stand-in camera did not start"
        time.sleep(0.02)
    time.sleep(0.2)
    yield backend, session
    session.stop()


def menu(control_id, value, choices, **extra):
    return CameraControl(control_id, control_id, ControlCategory.EXPOSURE, ControlType.MENU,
                         value, value, choices=choices, **extra)


def written(camera_dir):
    path = camera_dir / "written"
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


@pytest.mark.parametrize("control,position,value", [
    (menu("iso", "Auto", ["100", "Auto"]), 1, "Auto"),
    (menu("mode", 3, ["Manual", "Aperture"], choice_values=[1, 3]), 1, 3),
])
def test_menu_shows_camera_value(control, position, value):
    assert control.selected_choice() == position
    assert control.choice_value(position) == value


def test_unlisted_value_selects_nothing():
    control = menu("size", "val 0", ["Large", "Medium"])
    assert control.selected_choice() is None
    assert control.choice_value(2**32 - 1) is None


def test_control_applies_during_video(streaming, camera, camera_dir):
    backend, session = streaming
    assert backend.set_control(camera, COMPENSATION, "-2.3")
    assert written(camera_dir) == [f"--set-config-value {COMPENSATION}=-2.3"]
    assert session.running


def test_stopped_camera_stays_stopped(streaming, camera, camera_dir):
    backend, session = streaming
    with backend._paused_stream(camera):
        backend.stop_streaming(camera)
    assert not session.running


@pytest.mark.parametrize("use_camera", [
    lambda backend, camera, path: backend.start_streaming(camera),
    lambda backend, camera, path: backend.capture_photo(camera, path),
], ids=["video", "photo"])
def test_camera_use_waits_for_setting(streaming, camera, camera_dir, use_camera):
    backend, _session = streaming
    results = []
    user = threading.Thread(target=lambda: results.append(
        use_camera(backend, camera, str(camera_dir / "photo.jpg"))))
    with backend._paused_stream(camera):
        user.start()
        user.join(0.5)
        assert user.is_alive(), "gphoto2 ran while a setting was being applied"
    user.join(20)
    assert results == [True]


def test_batch_compares_with_camera(camera_dir, camera):
    """The camera's own dial moved ISO to Auto after the page read 100."""
    assert GPhoto2Backend().set_controls(camera, [(menu(ISO, "100", ["100", "Auto"]), "100")])
    assert written(camera_dir) == [f"--set-config-value {ISO}=100"]


def test_batch_reports_any_rejection(camera_dir, camera):
    changes = [(menu(COMPENSATION, "0", []), "rejected"), (menu(ISO, "Auto", []), "100")]
    assert not GPhoto2Backend().set_controls(camera, changes)
    assert len(written(camera_dir)) == 2


def test_failed_resume_frees_camera(streaming, camera, camera_dir, monkeypatch):
    backend, session = streaming
    with backend._paused_stream(camera):
        monkeypatch.setattr(session, "start", lambda: False)
    assert not backend.is_camera_streaming(camera)
    assert backend._active_streams == {}


def test_batch_restores_only_settings(camera_dir, camera):
    changes = [
        (menu(COMPENSATION, "0", ["-1", "0"]), "-1"),
        (menu(ISO, "Auto", ["Auto"]), "Auto"),
        (menu("/main/actions/eosremoterelease", "None", ["None", "Immediate"]), "Immediate"),
        (menu("/main/settings/datetime", "1790011440", []), "1700000000"),
    ]
    assert GPhoto2Backend().set_controls(camera, changes)
    assert written(camera_dir) == [f"--set-config-value {COMPENSATION}=-1"]


def test_preview_keeps_camera_timing(camera_dir):
    """FFmpeg neither repeats, drops nor retimes the camera's frames."""
    output = camera_dir / "preview.ts"
    session = GPhotoSession(PORT, 45872)
    receiver = subprocess.Popen(
        ["ffmpeg", "-nostdin", "-loglevel", "error", "-i", "udp://127.0.0.1:45872", "-t", "3",
         "-c", "copy", str(output)])
    try:
        assert session.start()
        receiver.wait(timeout=20)
    finally:
        session.stop()
        receiver.kill()
        receiver.wait(timeout=5)
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "packet=pts_time", "-of", "json", str(output)],
        check=True, capture_output=True, timeout=20)
    times = [float(packet["pts_time"]) for packet in json.loads(probe.stdout)["packets"]]
    rate = (len(times) - 1) / (max(times) - min(times))
    assert 14 <= rate <= 17.5, f"17 FPS camera became {rate:.1f} FPS"
