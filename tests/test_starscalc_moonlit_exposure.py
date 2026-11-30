'''
starscalc brightness_scale: a longer (moonlit-target) exposure analysed at the reference
brightness gives the same cloud cover and sky features as the reference exposure, while
stars are counted on the frame as captured.
'''

import cv2
import numpy as np

from frankAllSkyCam import starscalc as sc, displaystretch as ds


def _sky(level, stars=(), star_add=0):
    # moonlit blue clear sky (BGR) with a grey mean of about level
    rng = np.random.default_rng(3)
    colour = np.array([1.5, 1.0, 0.5]) * level
    img = np.clip(rng.normal(0.0, 1.5, (480, 640, 3)) + colour, 0, 255)
    for y, x in stars:
        img[y - 1:y + 2, x - 1:x + 2] += star_add
    return np.clip(img, 0, 255).astype(np.uint8)


CAL = dict(clear_rate=0.65, moon_rate_coeff=15.9, nbr_clear_dark=0.09, nbr_clear_slope=0.46,
           clear_star_count=95.0)


def _analyse(tmp_path, img, exposure, scale=None, name="f.jpg"):
    path = str(tmp_path / name)
    cv2.imwrite(path, img, [cv2.IMWRITE_JPEG_QUALITY, 100])
    feats = {}
    stars, cloud = sc.analyze_sky_robust(path, 0.65, 0.4, 30, exposure_secs=exposure, sun_alt_deg=-40.0,
                                         moon_factor=0.5, moon_brightness=0.3, night_calibration=CAL,
                                         features=feats, brightness_scale=scale)
    return stars, cloud, feats


def test_scaled_long_exposure_matches_the_reference_exposure(tmp_path, monkeypatch):
    monkeypatch.setattr(sc, "_get_obstruction_mask", lambda gray, roi, is_night: np.zeros_like(gray))
    ref = _sky(30)
    ratio = ds.exposure_ratio(30, 60)                 # ~2.4x longer exposure renders the sky at 60
    long = ds.scale_exposure(ref, ratio)
    _, c_ref, f_ref = _analyse(tmp_path, ref, 6.0, None, "a.jpg")
    _, c_long, f_long = _analyse(tmp_path, long, 6.0 * ratio, 1.0 / ratio, "b.jpg")
    assert c_ref < 20
    assert abs(c_ref - c_long) <= 3
    assert abs(f_ref["rate"] - f_long["rate"]) / f_ref["rate"] < 0.05
    assert abs(f_ref["exposure"] - f_long["exposure"]) < 0.05
    assert abs(f_ref["nbr"] - f_long["nbr"]) < 0.03


def test_without_scale_the_brighter_frame_reads_as_cloud(tmp_path, monkeypatch):
    monkeypatch.setattr(sc, "_get_obstruction_mask", lambda gray, roi, is_night: np.zeros_like(gray))
    ref = _sky(30)
    ratio = ds.exposure_ratio(30, 60)
    long = ds.scale_exposure(ref, ratio)
    _, c_ref, _ = _analyse(tmp_path, ref, 6.0, None, "a.jpg")
    _, c_unscaled, _ = _analyse(tmp_path, long, 6.0 * ratio, None, "b.jpg")
    assert c_unscaled > c_ref + 10


def test_stars_are_counted_on_the_captured_frame(tmp_path, monkeypatch):
    monkeypatch.setattr(sc, "_get_obstruction_mask", lambda gray, roi, is_night: np.zeros_like(gray))
    seen = {}
    real = sc._star_counts

    def spy(gray, sky, mc, sens, gate_gray=None, **kw):
        seen["star_mean"] = float(gray.mean())
        seen["gate_mean"] = float(gate_gray.mean())
        return real(gray, sky, mc, sens, gate_gray=gate_gray, **kw)
    monkeypatch.setattr(sc, "_star_counts", spy)
    long = _sky(60)
    _analyse(tmp_path, long, 10.0, 0.4)
    assert seen["star_mean"] > seen["gate_mean"] + 15
