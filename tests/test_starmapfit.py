'''
Star-map calibration maths: the fit recovers a known camera geometry (level or tilted)
from synthetic night frames, detects a mirrored frame, and converts to the VirtualSky
settings.
'''

import datetime

import numpy as np
import pytest

from frankAllSkyCam import starmapfit as smf

LAT, LON, ELEV = 44.75, 9.29, 1150
WIDTH, HEIGHT = 1024, 768
TRUE = dict(cx=508.2, cy=386.4, radius=453.8, rotation=6.54)
EPOCH = datetime.datetime(2026, 10, 15, 0, 35, tzinfo=datetime.timezone.utc).timestamp()
# a camera tilted by about 5 degrees, in VirtualSky terms
TILTED = smf.Fit(cx=502.0, cy=372.0, radius=452.0, az=176.0, latitude=40.5, lon_offset=-2.0,
                 orientation=1, rms=0.0, matched=0, per_frame_matched=[])


def _draw(x, y, mag, seed, false_stars=120):
    rng = np.random.default_rng(seed)
    img = rng.normal(20, 2.0, (HEIGHT, WIDTH))
    # catalogue objects plus fainter real stars the catalogue does not list
    fx, fy = rng.uniform(0, WIDTH, false_stars), rng.uniform(0, HEIGHT, false_stars)
    amps = np.r_[120 * 10 ** (-0.25 * np.clip(mag, -2, 3)), rng.uniform(15, 40, false_stars)]
    yy, xx = np.mgrid[0:HEIGHT, 0:WIDTH]
    for sx, sy, a in zip(np.r_[x, fx], np.r_[y, fy], amps):
        if 3 <= sx < WIDTH - 3 and 3 <= sy < HEIGHT - 3:
            x0, y0 = int(sx), int(sy)
            win = (slice(y0 - 4, y0 + 5), slice(x0 - 4, x0 + 5))
            img[win] += a * np.exp(-((xx[win] - sx) ** 2 + (yy[win] - sy) ** 2) / (2 * 1.2 ** 2))
    return np.clip(img, 0, 255).astype(np.uint8)


def render(epoch, cx, cy, radius, rotation, orientation=1, seed=1, false_stars=120):
    # a level camera, from the apparent altitude and azimuth of each object
    cat = smf.catalogue(epoch, LAT, LON, ELEV)
    x, y = smf.project(cat.az, cat.alt, cx, cy, radius, rotation, orientation)
    return _draw(x, y, cat.mag, seed, false_stars), cat


def render_fit(epoch, fit, seed=1):
    cat = smf.catalogue(epoch, LAT, LON, ELEV)
    x, y = smf.fit_positions(fit, cat)
    return _draw(x, y, cat.mag, seed), cat


def _inside(x, y):
    return (x > 5) & (x < WIDTH - 5) & (y > 5) & (y < HEIGHT - 5)


def _position_error(fit, cat, x_true, y_true):
    x, y = smf.fit_positions(fit, cat)
    ok = _inside(x_true, y_true)
    return np.hypot(x - x_true, y - y_true)[ok].max()


def test_project_matches_the_hand_calibration_convention():
    # zenith at the centre, the horizon due north rotated by `rotation` towards the left
    x, y = smf.project(np.array([0.0, 90.0]), np.array([90.0, 0.0]), 500, 400, 450, 0)
    assert x[0] == pytest.approx(500) and y[0] == pytest.approx(400)
    assert x[1] == pytest.approx(50) and y[1] == pytest.approx(400)  # east on the left


def test_virtualsky_projection_of_a_level_camera_matches_the_simple_model():
    cat = smf.catalogue(EPOCH, LAT, LON, ELEV)
    level = smf.Fit(cx=508.2, cy=386.4, radius=453.8, az=180 - 6.54, latitude=LAT, lon_offset=0.0,
                    orientation=1, rms=0, matched=0, per_frame_matched=[])
    x, y = smf.fit_positions(level, cat)
    x0, y0 = smf.project(cat.az, cat.alt, 508.2, 386.4, 453.8, 6.54)
    # differs only by the precession since J2000 (VirtualSky's catalogue epoch), a few px
    assert np.hypot(x - x0, y - y0).max() < 4.0


def test_detect_stars_finds_rendered_stars():
    img, cat = render(EPOCH, **TRUE)
    xy, strength = smf.detect_stars(img)
    x, y = smf.project(cat.az, cat.alt, **TRUE)
    inside = _inside(x, y)
    d = np.hypot(x[inside, None] - xy[None, :, 0], y[inside, None] - xy[None, :, 1]).min(axis=1)
    assert np.mean(d < 1.0) > 0.9


def test_fit_recovers_a_level_camera():
    img, cat = render(EPOCH, **TRUE)
    fit = smf.fit_frame(smf.detect_stars(img)[0], cat, WIDTH, HEIGHT)
    assert fit.orientation == 1
    x_true, y_true = smf.project(cat.az, cat.alt, **TRUE)
    assert _position_error(fit, cat, x_true, y_true) < 0.5
    assert fit.cx == pytest.approx(TRUE["cx"], abs=1.5)
    assert fit.radius == pytest.approx(TRUE["radius"], abs=1.0)
    assert fit.matched >= 20 and fit.rms < 0.5


def test_fit_recovers_a_tilted_camera():
    img, cat = render_fit(EPOCH, TILTED)
    fit = smf.fit_frame(smf.detect_stars(img)[0], cat, WIDTH, HEIGHT)
    x_true, y_true = smf.fit_positions(TILTED, cat)
    assert _position_error(fit, cat, x_true, y_true) < 0.5
    assert fit.latitude == pytest.approx(TILTED.latitude, abs=0.2)
    assert fit.lon_offset == pytest.approx(TILTED.lon_offset, abs=0.3)
    assert fit.az == pytest.approx(TILTED.az, abs=0.3)
    assert fit.matched >= 20 and fit.rms < 0.5


def test_joint_fit_over_two_frames_of_a_tilted_camera():
    frames = []
    for i, hours in enumerate((0, 2.5)):
        img, cat = render_fit(EPOCH + hours * 3600, TILTED, seed=i + 3)
        frames.append((smf.detect_stars(img)[0], cat))
    start = smf.fit_frame(frames[0][0], frames[0][1], WIDTH, HEIGHT)
    joint = smf.fit_joint(frames, start)
    for xy, cat in frames:
        x_true, y_true = smf.fit_positions(TILTED, cat)
        assert _position_error(joint, cat, x_true, y_true) < 0.5
    assert len(joint.per_frame_matched) == 2 and min(joint.per_frame_matched) >= 20


def test_mirrored_frame_is_detected():
    img, cat = render(EPOCH, orientation=-1, **TRUE)
    fit = smf.fit_frame(smf.detect_stars(img)[0], cat, WIDTH, HEIGHT)
    assert fit.orientation == -1


def test_virtualsky_settings():
    fit = smf.Fit(cx=508.2113, cy=386.3841, radius=453.7896, az=173.4613, latitude=46.1951,
                  lon_offset=0.1884, orientation=1, rms=1.9, matched=40, per_frame_matched=[40])
    s = smf.to_virtualsky(fit, LON)
    assert s["az"] == 173.46
    assert s["box"] == {"left": 54.4, "top": -67.4, "size": 907.6}
    assert s["horizon_radius"] == 453.8
    assert (s["latitude"], s["longitude"]) == (46.195, 9.478)
