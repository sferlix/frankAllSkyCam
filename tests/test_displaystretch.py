'''
Unit tests for displaystretch.py: the fixed curve, the grey balance and its fade-out,
the sun-altitude fade, the running sky colour and the never-raise file handling.
'''

import os

import cv2
import numpy as np

from frankAllSkyCam import displaystretch as ds


def _frame(bgr, size=(240, 320)):
    return np.full(size + (3,), bgr, dtype=np.uint8)


def _write(tmp_path, bgr, name="frame.jpg"):
    path = str(tmp_path / name)
    cv2.imwrite(path, _frame(bgr), [cv2.IMWRITE_JPEG_QUALITY, 100])
    os.makedirs(tmp_path / "log", exist_ok=True)
    return path


def test_reference_background_lands_on_target():
    ref = int(round(ds.REFERENCE_BACKGROUND * 255))
    out = ds.stretch(_frame((ref, ref, ref)), 0.20, np.ones(3))
    assert abs(int(out[0, 0, 0]) - round(0.20 * 255)) <= 1


def test_curve_keeps_black_white_and_order(monkeypatch):
    monkeypatch.setattr(ds, "LUMA_DENOISE_H", 0)  # a spatial filter blends the neighbouring levels
    levels = np.arange(256, dtype=np.uint8).reshape(1, 256, 1).repeat(3, axis=2)
    out = ds.stretch(levels, 0.20, np.ones(3))[0, :, 0].astype(int)
    assert out[0] == 0 and out[255] == 255
    assert np.all(np.diff(out) >= 0)
    assert out[32] > 32  # night sky lifted


def _cool_grey(b, g, r):
    # slightly cool grey: blue a little above red, green in between, no green cast
    return 0 < b - r <= 10 and r <= g <= b


def test_grey_balance_neutralises_a_green_sky():
    image = _frame((24, 36, 25))
    out = ds.stretch(image, 0.20, ds.neutral_gains(ds.sky_background(image)))
    assert _cool_grey(*out[0, 0].astype(int))


def test_grey_balance_fades_out_on_a_weak_channel():
    assert ds.neutral_strength(np.array([0.35, 0.12, 0.0])) == 0.0
    assert np.allclose(ds.neutral_gains(np.array([0.35, 0.12, 0.0])), 1.0)
    assert ds.neutral_strength(np.array([0.1, 0.1, 0.1])) == 1.0
    assert 0.0 < ds.neutral_strength(np.array([0.1, 0.1, 8 / 255.0])) < 1.0


def test_sun_fade():
    assert ds.sun_fade(-30.0) == 1.0
    assert ds.sun_fade(None) == 1.0
    assert ds.sun_fade(-5.0) == 0.0
    assert 0.0 < ds.sun_fade(-9.0) < 1.0


def test_night_frame_is_rewritten(tmp_path):
    path = _write(tmp_path, (24, 36, 25))
    assert ds.applyToFile(path, str(tmp_path), 0.20, True, -40.0, now=1000.0)
    b, g, r = cv2.imread(path)[100, 100].astype(int)
    assert min(b, g, r) > 40 and _cool_grey(b, g, r)
    assert sorted(os.listdir(tmp_path)) == ["frame.jpg", "log"]  # no temp file left


def test_stretch_without_grey_balance_still_lifts(tmp_path):
    path = _write(tmp_path, (24, 36, 25))
    assert ds.applyToFile(path, str(tmp_path), 0.20, False, -40.0)
    b, g, r = cv2.imread(path)[100, 100].astype(int)
    assert g > 36 and g - b > 5  # brighter, colour kept
    assert not os.path.exists(tmp_path / ds.STATE_FILE)


def test_disabled_or_daylight_leaves_the_file_untouched(tmp_path):
    path = _write(tmp_path, (24, 36, 25))
    before = open(path, "rb").read()
    assert not ds.applyToFile(path, str(tmp_path), 0.0, True, -40.0)
    assert not ds.applyToFile(path, str(tmp_path), 0.20, True, -4.0)
    assert open(path, "rb").read() == before


def test_twilight_colour_cast_is_not_brightened(tmp_path):
    path = _write(tmp_path, (95, 30, 2))  # deep-twilight cobalt: red crushed out
    before = open(path, "rb").read()
    assert not ds.applyToFile(path, str(tmp_path), 0.20, True, -9.0)
    assert open(path, "rb").read() == before
    assert not ds.applyToFile(path, str(tmp_path), 0.20, False, -9.0)
    assert open(path, "rb").read() == before


def test_unreadable_file_never_raises(tmp_path):
    os.makedirs(tmp_path / "log")
    bad = tmp_path / "bad.jpg"
    bad.write_bytes(b"not a jpeg")
    assert not ds.applyToFile(str(bad), str(tmp_path), 0.20, True, -40.0)
    assert bad.read_bytes() == b"not a jpeg"
    assert not ds.applyToFile(str(tmp_path / "missing.jpg"), str(tmp_path), 0.20, True, -40.0)


def test_running_sky_colour_at_night_but_not_in_twilight(tmp_path):
    first = ds.sky_background(_frame((24, 36, 25)))
    second = ds.sky_background(_frame((36, 36, 36)))
    os.makedirs(tmp_path / "log")
    ds._running_background(str(tmp_path), first, 1000.0)
    night = ds._running_background(str(tmp_path), second, 1060.0)
    expected = (1 - ds.COLOUR_AVERAGE_WEIGHT) * first + ds.COLOUR_AVERAGE_WEIGHT * second
    assert np.allclose(night, expected, atol=1e-5)
    twilight = ds._running_background(str(tmp_path), first, 1120.0, weight=1.0)
    assert np.allclose(twilight, first, atol=1e-5)
    stale = ds._running_background(str(tmp_path), second, 1120.0 + ds.STATE_MAX_AGE_SECS + 1)
    assert np.allclose(stale, second, atol=1e-5)


def test_sky_target_follows_the_moon():
    assert np.allclose(ds.sky_target(None), ds.SKY_TARGET_BGR)
    assert np.allclose(ds.sky_target(0.0), ds.SKY_TARGET_BGR)
    half = ds.sky_target(ds.MOON_FULL_BRIGHTNESS / 2)
    assert ds.SKY_TARGET_BGR[0] < half[0] < ds.MOON_TARGET_BGR[0]
    assert np.allclose(ds.sky_target(0.3), ds.MOON_TARGET_BGR)


def test_sky_coolness_shifts_the_dark_sky_target_only():
    assert np.allclose(ds.sky_target(0.0, 0.0), ds.SKY_TARGET_BGR)
    assert np.allclose(ds.sky_target(0.0, 0.07), [1.15, 1.0, 0.85])
    assert np.allclose(ds.sky_target(0.3, 0.07), ds.MOON_TARGET_BGR)


def test_sky_coolness_reaches_the_file(tmp_path):
    a = _write(tmp_path, (40, 32, 20), "a.jpg")
    b = _write(tmp_path, (40, 32, 20), "b.jpg")
    assert ds.applyToFile(a, str(tmp_path), 0.20, True, -40.0, now=1000.0)
    os.remove(tmp_path / ds.STATE_FILE)
    assert ds.applyToFile(b, str(tmp_path), 0.20, True, -40.0, now=1000.0, sky_coolness=0.07)
    pa, pb = cv2.imread(a)[100, 100].astype(int), cv2.imread(b)[100, 100].astype(int)
    assert pb[0] - pb[2] > pa[0] - pa[2]


def test_moonlit_sky_turns_blue_and_the_moon_stays_white():
    sky = (32, 25, 11)                       # captured moonlit clear sky, BGR
    image = _frame(sky)
    image[100:120, 100:120] = (207, 200, 150)  # bluish-white Moon glare
    bg = ds.sky_background(image)
    moonlit = ds.stretch(image, 0.20, ds.neutral_gains(bg, ds.sky_target(0.05)))
    b, g, r = moonlit[10, 10].astype(int)
    assert b > g > r and b > r + 15          # blue sky, no green cast
    mb, mg, mr = moonlit[110, 110].astype(int)
    assert abs(mr - mb) <= 12                # glare near white, not salmon


def test_stars_and_milky_way_do_not_turn_pink():
    image = _frame((24, 36, 25))             # green-cast moonless sky, BGR
    image[60:64, 60:64] = (60, 95, 85)       # Milky Way-like brighter patch
    image[150:152, 150:152] = (150, 200, 185)  # yellowish star
    out = ds.stretch(image, 0.20, ds.neutral_gains(ds.sky_background(image)))
    for y, x in ((62, 62), (151, 151)):
        b, g, r = out[y, x].astype(int)
        assert r - g <= 8, (y, x, b, g, r)


def test_moon_brightness_reaches_the_file(tmp_path):
    a = _write(tmp_path, (40, 32, 20), "a.jpg")
    b = _write(tmp_path, (40, 32, 20), "b.jpg")
    assert ds.applyToFile(a, str(tmp_path), 0.20, True, -40.0, now=1000.0)
    os.remove(tmp_path / ds.STATE_FILE)
    assert ds.applyToFile(b, str(tmp_path), 0.20, True, -40.0, now=1000.0, moon_brightness=0.05)
    pa, pb = cv2.imread(a)[100, 100].astype(int), cv2.imread(b)[100, 100].astype(int)
    assert pb[0] - pb[2] > pa[0] - pa[2] + 10


def _grainy_sky_with_faint_stars():
    rng = np.random.default_rng(1)
    image = np.clip(rng.normal(32, 2.0, (240, 320, 3)), 0, 255)
    stars = [(40 + 30 * i, 40 + 37 * j) for i in range(6) for j in range(7)]
    for y, x in stars:
        image[y, x] += 9  # a faint star: about 4.5 noise levels above the sky
    return image.astype(np.uint8), stars


def _contrast(out, stars):
    g = cv2.cvtColor(out, cv2.COLOR_BGR2GRAY).astype(np.float32)
    local = cv2.medianBlur(g.astype(np.uint8), 9).astype(np.float32)
    return float(np.median([g[y, x] - local[y, x] for y, x in stars]))


def _grain(out):
    g = cv2.cvtColor(out, cv2.COLOR_BGR2GRAY).astype(np.float32)
    return float(np.std(g - cv2.GaussianBlur(g, (0, 0), 2.0)))


def test_denoise_smooths_the_sky_but_keeps_faint_stars(monkeypatch):
    image, stars = _grainy_sky_with_faint_stars()
    monkeypatch.setattr(ds, "LUMA_DENOISE_H", 0)
    plain = ds.stretch(image, 0.20, np.ones(3))
    monkeypatch.setattr(ds, "LUMA_DENOISE_H", 4)
    smooth = ds.stretch(image, 0.20, np.ones(3))
    assert _grain(smooth) < 0.75 * _grain(plain)
    assert _contrast(smooth, stars) > 0.7 * _contrast(plain, stars)


def test_denoise_is_not_weakened_by_dark_foreground(monkeypatch):
    # trees and the frame border are darker and less noisy than the sky; they must not lower
    # the noise level the star protection is judged against
    image, stars = _grainy_sky_with_faint_stars()
    dark = image.copy()
    dark[:, :150] = 2  # below the black point: pure black after the stretch
    monkeypatch.setattr(ds, "LUMA_DENOISE_H", 0)
    plain = ds.stretch(dark, 0.20, np.ones(3))
    monkeypatch.setattr(ds, "LUMA_DENOISE_H", 4)
    smooth = ds.stretch(dark, 0.20, np.ones(3))
    sky = (slice(None), slice(170, None))
    assert _grain(smooth[sky]) < 0.75 * _grain(plain[sky])


def test_stretch_target_rises_with_the_moon():
    assert ds.stretch_target(0.15, 0.25, None) == 0.15
    assert ds.stretch_target(0.15, 0.25, 0.0) == 0.15
    assert ds.stretch_target(0.15, None, 0.5) == 0.15
    half = ds.stretch_target(0.15, 0.25, ds.MOONLIT_STRETCH_FULL_BRIGHTNESS / 2)
    assert abs(half - 0.20) < 1e-9
    assert ds.stretch_target(0.15, 0.25, 0.6) == 0.25


def test_moonlit_frame_is_brighter_than_with_the_night_setting(tmp_path):
    a = _write(tmp_path, (40, 32, 20), "a.jpg")
    b = _write(tmp_path, (40, 32, 20), "b.jpg")
    assert ds.applyToFile(a, str(tmp_path), 0.15, True, -40.0, now=1000.0, moon_brightness=0.3)
    os.remove(tmp_path / ds.STATE_FILE)
    assert ds.applyToFile(b, str(tmp_path), 0.15, True, -40.0, now=1000.0, moon_brightness=0.3,
                          moonlit_target=0.25)
    ga = cv2.cvtColor(cv2.imread(a), cv2.COLOR_BGR2GRAY)[100, 100]
    gb = cv2.cvtColor(cv2.imread(b), cv2.COLOR_BGR2GRAY)[100, 100]
    assert int(gb) > int(ga) + 15


def test_moonlit_setting_does_not_enable_a_disabled_stretch(tmp_path):
    path = _write(tmp_path, (40, 32, 20))
    before = open(path, "rb").read()
    assert not ds.applyToFile(path, str(tmp_path), 0.0, True, -40.0, moon_brightness=0.5, moonlit_target=0.25)
    assert open(path, "rb").read() == before


def test_scale_exposure_follows_the_tone_curve_and_keeps_clipping():
    image = np.array([[[0, 32, 60], [120, 249, 255]]], dtype=np.uint8)
    half = ds.scale_exposure(image, 0.5)
    assert half[0, 0, 0] == 0 and half[0, 1, 2] == 255
    assert half[0, 0, 1] < 32 and half[0, 0, 2] < 60
    back = ds.to_encoded(ds.to_linear(60 / 255.0) * 0.5) * 255
    assert abs(int(half[0, 0, 2]) - back) <= 1
    assert np.array_equal(ds.scale_exposure(image, 1.0)[0, 0], image[0, 0])


def test_exposure_ratio_inverts_scale_exposure():
    r = ds.exposure_ratio(60, 30)
    assert 0.3 < r < 0.5
    sky = np.full((4, 4, 3), 60, dtype=np.uint8)
    assert abs(int(ds.scale_exposure(sky, r)[0, 0, 0]) - 30) <= 1


def test_longer_moonlit_exposure_does_not_change_the_display_brightness(tmp_path):
    ref = int(round(ds.REFERENCE_BACKGROUND * 255))
    long_bg = int(round(ds.reference_background(2.5) * 255))
    assert long_bg > ref + 15
    a = ds.stretch(_frame((ref, ref, ref)), 0.25, np.ones(3))
    b = ds.stretch(_frame((long_bg, long_bg, long_bg)), 0.25, np.ones(3), reference=ds.reference_background(2.5))
    assert abs(int(a[0, 0, 0]) - int(b[0, 0, 0])) <= 2


def test_moonlit_local_contrast_raises_cloud_contrast_and_is_off_at_zero():
    yy, xx = np.mgrid[:240, :320]
    cloud = 60 + 12 * np.exp(-((xx - 160) ** 2 + (yy - 120) ** 2) / (2 * 40.0 ** 2))   # a faint lit cloud
    img = np.repeat(cloud[..., None], 3, axis=2).astype(np.uint8)
    assert np.array_equal(ds.moonlit_local_contrast(img, 0.0), img)
    out = ds.moonlit_local_contrast(img, 0.6).astype(int)
    assert out[..., 1].std() > 1.3 * img[..., 1].astype(int).std()


def test_moonlit_edge_dim_darkens_only_beyond_the_radius():
    img = np.full((768, 1024, 3), 100, np.uint8)
    out = ds.moonlit_edge_dim(img, 0.41, 1.0)
    assert out[384, 512].tolist() == [100, 100, 100]
    assert out[384, 5].max() == round(100 * ds.MOONLIT_EDGE_KEEP)
    assert np.array_equal(ds.moonlit_edge_dim(img, 0.0, 1.0), img)
    assert np.array_equal(ds.moonlit_edge_dim(img, 0.41, 0.0), img)


def test_moonlit_contrast_and_edge_dim_only_under_the_moon(tmp_path):
    rng = np.random.default_rng(1)
    base = np.clip(rng.normal(32, 3, (768, 1024, 3)), 0, 255).astype(np.uint8)
    outs = {}
    for name, mb in (("dark", 0.0), ("moon", 0.2)):
        for opt in (False, True):
            p = tmp_path / f"{name}{opt}.jpg"
            cv2.imwrite(str(p), base)
            kw = dict(moonlit_contrast=0.6, moonlit_edge_radius=0.41) if opt else {}
            ds.applyToFile(str(p), str(tmp_path), 0.15, sun_alt=-30.0, now=0, moon_brightness=mb, **kw)
            outs[(name, opt)] = cv2.imread(str(p)).astype(int)
    assert np.abs(outs[("dark", True)] - outs[("dark", False)]).max() <= 1
    assert outs[("moon", True)][384, 5].mean() < outs[("moon", False)][384, 5].mean()


def test_row_lines_are_removed_but_sky_gradient_and_stars_stay():
    rng = np.random.default_rng(3)
    yy, xx = np.mgrid[:256, :512]
    sky = 40 + 20 * yy / 256.0 + 10 * np.sin(xx / 60.0)
    lines = np.zeros_like(sky)
    lines[:, 256:] = rng.normal(0, 1.5, (256, 1))            # lines on the right half only
    img = np.repeat((sky + lines)[..., None], 3, axis=2)
    img[100:103, 100:103] = 200                               # a star
    img = np.clip(img + 0.5, 0, 255).astype(np.uint8)
    out = ds.remove_row_lines(img).astype(np.float32)
    def row_lines(a):
        g = a[:, 300:500, 1].astype(np.float32)
        return (g - cv2.blur(g, (1, 5))).mean(axis=1)[5:-5].std()
    assert row_lines(out) < 0.4 * row_lines(img)
    assert abs(out[20:236, 20:236, 1].mean() - img[20:236, 20:236, 1].mean()) < 0.3
    assert out[101, 101, 1] > 190
