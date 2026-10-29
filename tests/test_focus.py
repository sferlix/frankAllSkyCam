'''
Unit tests for focus.py: the star-width and sharpness focus numbers, the MJPEG splitter,
the zoom box, the mode choice, the start-up instructions and the crontab backup/restore.
'''

import json

import cv2
import numpy as np

from frankAllSkyCam import focus


def _star_field(sigma, seed=0, n=12, size=256):
    rng = np.random.default_rng(seed)
    img = rng.normal(20, 1.5, (size, size))
    yy, xx = np.mgrid[:size, :size]
    for k in range(n):
        cy, cx = 30 + (k // 4) * 70, 30 + (k % 4) * 60
        img += 120 * np.exp(-((xx - cx) ** 2 + (yy - cy) ** 2) / (2 * sigma ** 2)) * (1.2 / sigma) ** 2
    return np.clip(img, 0, 255).astype(np.uint8)


def test_sharper_stars_are_narrower():
    sharp, n_sharp = focus.star_fwhm(_star_field(1.0))
    soft, n_soft = focus.star_fwhm(_star_field(2.5))
    assert n_sharp >= 10 and n_soft >= 10
    assert sharp < soft


def test_no_stars_and_hot_pixels_give_no_width():
    rng = np.random.default_rng(1)
    sky = np.clip(rng.normal(20, 1.5, (128, 128)), 0, 255).astype(np.uint8)
    assert focus.star_fwhm(sky) == (None, 0)
    sky[40, 40] = 200  # a single hot pixel
    assert focus.star_fwhm(sky) == (None, 0)


def test_saturated_stars_are_ignored():
    img = _star_field(1.0, n=4)
    img[20:41, 20:41] = 255
    _, n = focus.star_fwhm(img)
    assert n == 3


def test_sharpness_drops_with_blur_but_not_with_brightness():
    rng = np.random.default_rng(2)
    edges = (rng.random((200, 200)) > 0.5).astype(np.float32) * 120 + 40
    edges = cv2.resize(edges[::10, ::10], (200, 200), interpolation=cv2.INTER_NEAREST).astype(np.uint8)
    blurred = cv2.GaussianBlur(edges, (0, 0), 2.0)
    assert focus.sharpness(edges) > 2 * focus.sharpness(blurred)
    brighter = np.clip(edges.astype(np.float32) * 1.5, 0, 255).astype(np.uint8)
    assert abs(focus.sharpness(brighter) - focus.sharpness(edges)) / focus.sharpness(edges) < 0.3


def test_split_jpegs_keeps_a_partial_frame():
    a = cv2.imencode(".jpg", np.zeros((8, 8, 3), np.uint8))[1].tobytes()
    b = cv2.imencode(".jpg", np.full((8, 8, 3), 99, np.uint8))[1].tobytes()
    frames, rest = focus.split_jpegs(a + b[:10])
    assert frames == [a] and rest == b[:10]
    frames, rest = focus.split_jpegs(rest + b[10:])
    assert frames == [b] and rest == b""
    assert focus.split_jpegs(b"garbage") == ([], b"")


def test_zoom_box_stays_inside_the_frame():
    shape = (1520, 2028, 3)
    x0, y0, x1, y1 = focus.zoom_box(shape, (0.5, 0.5))
    assert x1 - x0 == focus.ZOOM_SIZE and y1 - y0 == focus.ZOOM_SIZE
    assert abs((x0 + x1) / 2 - 1014) <= 1
    assert focus.zoom_box(shape, (0.0, 0.0))[:2] == (0, 0)
    assert focus.zoom_box(shape, (1.0, 1.0))[2:] == (2028, 1520)


def test_choose_mode():
    assert focus.choose_mode("day", -40) == "day"
    assert focus.choose_mode("night", 30) == "night"
    assert focus.choose_mode("auto", -13) == "night"
    assert focus.choose_mode("auto", -8) == "day"
    assert focus.choose_mode("auto", 5) == "day"
    assert focus.choose_mode("auto", None) == "day"


def test_instructions_explain_the_tunnel_the_goal_and_how_to_stop():
    night = focus.instructions("night", 8080, 20, "127.0.0.1", 4.0, 16)
    assert "ssh -L 8080:localhost:8080" in night and "http://localhost:8080" in night
    assert "SMALLEST" in night and "--resume" in night and "20 minutes" in night
    assert "ssh -t -L 8080:localhost:8080" in night and "python3 -m frankAllSkyCam.focus" in night
    day = focus.instructions("day", 9000, 5, "0.0.0.0", 4.0, 16)
    assert "HIGHEST" in day and ":9000" in day and "0.0.0.0" in day
    widths = {len(line) for line in night.splitlines()}
    assert len(widths) == 1  # a closed box


def test_backup_is_restored_once_and_only_for_its_session(tmp_path):
    path = str(tmp_path / "backup.json")
    installed = []
    focus.write_backup(path, "abc", ["* * * * * job\n"])
    assert not focus.resume_from_backup(path, "other", install=installed.append)
    assert installed == []
    assert focus.resume_from_backup(path, "abc", install=installed.append)
    assert installed == [["* * * * * job\n"]]
    assert not focus.resume_from_backup(path, "abc", install=installed.append)
    focus.write_backup(path, "xyz", ["a\n"])
    assert focus.resume_from_backup(path, None, install=installed.append)
    assert installed[-1] == ["a\n"]


def test_focus_state_tracks_the_best_value():
    state = focus.FocusState("night")
    frame = cv2.cvtColor(_star_field(2.0), cv2.COLOR_GRAY2BGR)
    state.add_frame(frame)
    first = state.status()
    assert first["value"] is not None and first["best"] == first["value"] and first["frame"] == 1
    state.add_frame(cv2.cvtColor(_star_field(1.0), cv2.COLOR_GRAY2BGR))
    assert state.status()["best"] < first["best"]
    state.set_centre(0.2, 0.3)
    assert state.status()["best"] is None and state.status()["centre"] == (0.2, 0.3)


def test_a_killed_session_is_undone_before_a_new_pause(tmp_path):
    path = str(tmp_path / "backup.json")
    live = {"crontab": ["capture\n", "watchdog\n"]}

    def pause():
        original = list(live["crontab"])
        live["crontab"] = ["#" + l for l in original]
        return original

    def install(lines):
        live["crontab"] = list(lines)

    focus.pause_for_session(path, "first", pause, install)
    assert live["crontab"] == ["#capture\n", "#watchdog\n"]
    # the first session is killed: no restore; a second session starts
    focus.pause_for_session(path, "second", pause, install)
    assert json.load(open(path))["crontab"] == ["capture\n", "watchdog\n"]
    assert focus.resume_from_backup(path, "second", install=install)
    assert live["crontab"] == ["capture\n", "watchdog\n"]
    assert not focus.resume_from_backup(path, "first", install=install)  # the old fail-safe is a no-op
