'''
Display stretch for fixed-shutter (night and twilight-band) frames, in any exposure mode.

The camera renders the night sky dark: the sky background sits near REFERENCE_BACKGROUND
and --contrast has no effect with --immediate. applyToFile() brightens the saved frame
after the cloud/star analysis and the exposure feedback, so no measurement sees it:
 - colour balance in linear light (the camera's tone curve, TONE_CURVE, is undone first),
   to a slightly cool grey for a dark sky or to a moonlit blue under the Moon; balancing
   the encoded values instead would push brighter features (Milky Way, stars) to pink;
 - one fixed midtone curve on brightness only, the same factor for all three channels, so
   a background at REFERENCE_BACKGROUND (or where a longer moonlit exposure puts it, see
   exposure_scale) lands on the configured brightness and hues hold;
   under the Moon the brightness rises toward a separate moonlit setting (moonlit_target),
   since the moonlit sky carries enough signal to show its clouds brighter;
 - optionally, under the Moon, a mild local contrast on brightness (moonlit_contrast) that
   brings out moonlit clouds, and a dimming beyond a radius (moonlit_edge_radius) of the
   lens barrel and dome edge the Moon lights up; both rise with the Moon like the brightness;
 - the sensor's fine horizontal lines (row offsets that change from frame to frame and along
   the row) removed first, strip by strip, since the stretch makes them visible on a smooth sky;
 - colour noise smoothed and saturation lowered slightly, and colour faded on features much
   brighter than the sky (stars), whose colour at this scale is mostly debayer artefact;
 - the brightness grain the stretch lifts with the sky smoothed by non-local means, except
   on pixels clearly brighter than their surroundings, so faint stars keep their contrast.

The curve is the same for every frame and the balance follows a running average of the
sky colour, so a timelapse does not flicker and real brightness changes (moonrise,
clouds) stay visible; in twilight each frame uses its own sky colour. The balance fades
out when a colour channel of the sky is too weak to carry it, and the whole effect fades
out between FADE_FULL_SUN_ALT and FADE_ZERO_SUN_ALT, where the twilight-band frames hand
over to the ISP-exposed ones. In twilight it also fades out with the balance, so a colour
cast is never brightened.
'''

import json
import os
import time

import cv2
import numpy as np

REFERENCE_BACKGROUND = 32 / 255.0
BLACK_POINT = 4 / 255.0
ROI_RADIUS_RATIO = 0.35          # sky disc used for the background colour, x image width
SKY_MIN_GRAY = 12                # darker pixels in it (trees, frame border) are not sky
SKY_MIN_PIXELS = 1000
LUMA_BGR = np.array([0.114, 0.587, 0.299])

# camera tone curve (linear -> encoded, 16-bit pairs), libcamera vc4 imx477 tuning
TONE_CURVE = [0, 0, 1024, 5040, 2048, 9338, 3072, 12356, 4096, 15312, 5120, 18051, 6144, 20790,
              7168, 23193, 8192, 25744, 9216, 27942, 10240, 30035, 11264, 32005, 12288, 33975,
              13312, 35815, 14336, 37600, 15360, 39168, 16384, 40642, 18432, 43379, 20480, 45749,
              22528, 47753, 24576, 49621, 26624, 51253, 28672, 52698, 30720, 53796, 32768, 54876,
              36864, 57012, 40960, 58656, 45056, 59954, 49152, 61183, 53248, 62355, 57344, 63419,
              61440, 64476, 65535, 65535]
_LINEAR = np.array(TONE_CURVE[0::2], dtype=np.float64) / 65535.0
_ENCODED = np.array(TONE_CURVE[1::2], dtype=np.float64) / 65535.0
_TO_LINEAR_LUT = np.interp(np.arange(256) / 255.0, _ENCODED, _LINEAR).astype(np.float32)
CLIPPED_LEVEL = 250              # encoded level at and above which a pixel counts as clipped

STATE_FILE = "log/display_stretch_state.json"
COLOUR_AVERAGE_WEIGHT = 0.15     # weight of the newest frame in the running sky colour
TWILIGHT_SUN_ALT = -18.0         # above this the sky colour changes too fast to average
STATE_MAX_AGE_SECS = 1800        # older state is ignored (first frame of the night)

NEUTRAL_MIN_CHANNEL = 4 / 255.0  # weakest-channel background (above BLACK_POINT): no balance
NEUTRAL_FULL_CHANNEL = 12 / 255.0  # ... full balance
GAIN_LIMITS = (0.4, 3.0)
# balance target (BGR, linear light): a slightly cool grey for a dark sky, blending into
# MOON_TARGET_BGR as the Moon brightens (starscalc.moon_sky_brightness, full at
# MOON_FULL_BRIGHTNESS), since moonlight makes a clear sky genuinely blue and greying it
# turns the Moon salmon
SKY_TARGET_BGR = np.array([1.08, 1.0, 0.92])
MOON_TARGET_BGR = np.array([1.42, 1.0, 0.56])
MOON_FULL_BRIGHTNESS = 0.025
# the background brightness moves from the night setting to the moonlit one as the Moon
# brightens (starscalc.moon_sky_brightness), reaching it at this value
MOONLIT_STRETCH_FULL_BRIGHTNESS = 0.1
MOONLIT_CONTRAST_CLIP = 1.5      # CLAHE clip limit and tiles per side of the moonlit local contrast
MOONLIT_CONTRAST_TILES = 4
MOONLIT_EDGE_FADE = 0.03         # dimming ramps in over this fraction of the image width ...
MOONLIT_EDGE_KEEP = 0.25         # ... down to this share of the brightness

ROW_LINE_STRIP_PX = 128          # row offsets are measured in vertical strips this wide (half overlap)
ROW_LINE_KERNEL = 5              # ... as the median of the pixels' excess over this many rows around them
ROW_LINE_GRAY = (8, 230)         # pixels outside this range (frame border, Moon, lights) are not used
CHROMA_SIGMA_PX = 1.5            # colour (not brightness) smoothing
SATURATION = 0.85
HIGHLIGHT_FADE_ABOVE = 40.0      # luma above the sky background where colour is faded to ...
HIGHLIGHT_COLOUR_KEEP = 0.25     # ... this share
LUMA_DENOISE_H = 4               # non-local means strength on brightness after the stretch; 0 disables
STAR_KEEP_SIGMA = (1.5, 4.0)     # noise levels above the local sky where denoising fades out (full at the second)

FADE_FULL_SUN_ALT = -12.0
FADE_ZERO_SUN_ALT = -6.0

JPEG_QUALITY = 95


def mtf(x, m):
    # midtones transfer function: 0 -> 0, m -> 0.5, 1 -> 1
    return ((m - 1.0) * x) / ((2.0 * m - 1.0) * x - m)


def reference_background(exposure_scale=1.0):
    # REFERENCE_BACKGROUND as an exposure exposure_scale times longer renders it (encoded, 0..1)
    if exposure_scale == 1.0:
        return REFERENCE_BACKGROUND
    return float(to_encoded(to_linear(REFERENCE_BACKGROUND) * exposure_scale))


def midtone_for(target, reference=REFERENCE_BACKGROUND):
    # the midtone that maps reference (after the black point) to target
    ref = (reference - BLACK_POINT) / (1.0 - BLACK_POINT)
    return mtf(ref, target)


def to_linear(encoded):
    # encoded 0..1 values -> linear light, through the inverse TONE_CURVE
    return np.interp(encoded, _ENCODED, _LINEAR)


def to_encoded(linear):
    return np.interp(np.clip(linear, 0.0, 1.0), _LINEAR, _ENCODED).astype(np.float32)


def exposure_ratio(encoded_from, encoded_to):
    # linear-light ratio between two encoded brightness levels (0-255): how much longer an
    # exposure must be to move a sky from encoded_from to encoded_to
    lin = to_linear(np.array([encoded_from, encoded_to], dtype=np.float64) / 255.0)
    return float(lin[1] / max(lin[0], 1e-6))


def scale_exposure(image, factor):
    # the frame (uint8 BGR) as a factor times the exposure would have rendered it, through the
    # tone curve; pixels clipped in the original stay clipped
    lut = np.clip(to_encoded(_TO_LINEAR_LUT * np.float32(factor)) * 255.0 + 0.5, 0, 255).astype(np.uint8)
    lut[CLIPPED_LEVEL:] = 255
    return cv2.LUT(image, lut)


def _sky_pixels(image):
    h, w = image.shape[:2]
    yy, xx = np.ogrid[:h, :w]
    disc = (xx - w / 2.0) ** 2 + (yy - h / 2.0) ** 2 < (ROI_RADIUS_RATIO * w) ** 2
    sky = disc & (cv2.cvtColor(image, cv2.COLOR_BGR2GRAY) > SKY_MIN_GRAY)
    return sky if sky.sum() >= SKY_MIN_PIXELS else disc


def sky_background(image):
    # per-channel median of the sky disc, after the black point, 0..1 (BGR, encoded)
    bg = np.median(image[_sky_pixels(image)], axis=0) / 255.0
    return np.clip((bg - BLACK_POINT) / (1.0 - BLACK_POINT), 0.0, 1.0)


def neutral_strength(bg):
    # 0..1: how far the sky colour can be balanced, from its weakest channel
    weakest = float(np.min(bg))
    return float(np.clip((weakest - NEUTRAL_MIN_CHANNEL) / (NEUTRAL_FULL_CHANNEL - NEUTRAL_MIN_CHANNEL), 0.0, 1.0))


def sky_target(moon_brightness, coolness=0.0):
    # the colour (BGR, relative, linear light) the sky is balanced to under this Moon;
    # coolness moves the dark-sky target from red toward blue by that much
    w = 0.0
    if moon_brightness and moon_brightness > 0:
        w = min(1.0, moon_brightness / MOON_FULL_BRIGHTNESS)
    dark = SKY_TARGET_BGR + np.float64(coolness) * np.array([1.0, 0.0, -1.0])
    return dark + w * (MOON_TARGET_BGR - dark)


def stretch_target(target, moonlit_target, moon_brightness):
    # background brightness for this frame: target with no Moon, moonlit_target at
    # MOONLIT_STRETCH_FULL_BRIGHTNESS and above
    if moonlit_target is None or not moon_brightness or moon_brightness <= 0:
        return target
    w = min(1.0, moon_brightness / MOONLIT_STRETCH_FULL_BRIGHTNESS)
    return target + w * (moonlit_target - target)


def moonlit_weight(moon_brightness):
    # 0 without the Moon .. 1 from MOONLIT_STRETCH_FULL_BRIGHTNESS up
    if not moon_brightness or moon_brightness <= 0:
        return 0.0
    return min(1.0, moon_brightness / MOONLIT_STRETCH_FULL_BRIGHTNESS)


def moonlit_local_contrast(image, amount):
    # brightness blended amount (0..1) of the way toward its CLAHE; colour untouched
    if amount <= 0:
        return image
    ycc = cv2.cvtColor(image, cv2.COLOR_BGR2YCrCb)
    y = ycc[..., 0]
    eq = cv2.createCLAHE(MOONLIT_CONTRAST_CLIP, (MOONLIT_CONTRAST_TILES, MOONLIT_CONTRAST_TILES)).apply(y)
    ycc[..., 0] = np.clip(y.astype(np.float32) + np.float32(amount) * (eq.astype(np.float32) - y) + 0.5,
                          0, 255).astype(np.uint8)
    return cv2.cvtColor(ycc, cv2.COLOR_YCrCb2BGR)


def moonlit_edge_dim(image, radius, strength):
    # image dimmed beyond radius (fraction of the width, from the image centre), ramping over
    # MOONLIT_EDGE_FADE to MOONLIT_EDGE_KEEP of its brightness; strength 0..1 scales the effect
    if radius <= 0 or strength <= 0:
        return image
    h, w = image.shape[:2]
    yy, xx = np.ogrid[:h, :w]
    r = np.sqrt((xx - w / 2.0) ** 2 + (yy - h / 2.0) ** 2) / w
    ramp = np.clip((r - radius) / MOONLIT_EDGE_FADE, 0.0, 1.0)
    factor = 1.0 - np.float32(strength) * (1.0 - MOONLIT_EDGE_KEEP) * ramp
    return np.clip(image.astype(np.float32) * factor[..., None] + 0.5, 0, 255).astype(np.uint8)


def neutral_gains(bg, target=SKY_TARGET_BGR):
    # linear-light gains that bring the sky background bg (as sky_background() returns it) to
    # target at its own luminance, scaled by neutral_strength
    bg = np.asarray(bg, dtype=np.float64)
    strength = neutral_strength(bg)
    if strength <= 0.0:
        return np.ones(3)
    lin = np.maximum(to_linear(bg * (1.0 - BLACK_POINT) + BLACK_POINT), 1e-6)
    gains = np.clip(float(LUMA_BGR @ lin) / lin, *GAIN_LIMITS) * np.asarray(target, dtype=np.float64)
    return 1.0 + strength * (gains - 1.0)


def sun_fade(sun_alt):
    # 1 in full night, 0 from FADE_ZERO_SUN_ALT upward
    if sun_alt is None:
        return 1.0
    return float(np.clip((FADE_ZERO_SUN_ALT - sun_alt) / (FADE_ZERO_SUN_ALT - FADE_FULL_SUN_ALT), 0.0, 1.0))


def _calm_colour(image, sky):
    # colour smoothed and slightly desaturated, and faded on features far brighter than the sky
    ycc = cv2.cvtColor(image, cv2.COLOR_BGR2YCrCb).astype(np.float32)
    luma = ycc[..., 0]
    sky_luma = float(np.median(luma[sky]))
    keep = SATURATION * (1.0 - (1.0 - HIGHLIGHT_COLOUR_KEEP) *
                         np.clip((luma - sky_luma) / HIGHLIGHT_FADE_ABOVE, 0.0, 1.0))
    for c in (1, 2):
        chroma = cv2.GaussianBlur(ycc[..., c] - 128.0, (0, 0), CHROMA_SIGMA_PX)
        ycc[..., c] = 128.0 + keep * chroma
    ycc = np.clip(ycc + 0.5, 0, 255).astype(np.uint8)
    if LUMA_DENOISE_H > 0:
        ycc[..., 0] = _denoise_keeping_stars(ycc[..., 0], sky)
    return cv2.cvtColor(ycc, cv2.COLOR_YCrCb2BGR)


def _sky_noise(excess, sky):
    # noise of the sky pixels' excess over their local median: rms after clipping stars, so it
    # moves smoothly with the noise instead of in whole grey levels like a median of integers
    e = excess[sky]
    core = np.abs(e) <= max(3.0 * 1.4826 * float(np.median(np.abs(e))), 2.0)
    return max(float(np.sqrt(np.mean(e[core] ** 2))) if core.any() else 0.0, 0.5)


def _denoise_keeping_stars(luma, sky):
    # the stretch lifts the sensor grain with the sky: smooth it on brightness only, but keep
    # the original pixels where they stand STAR_KEEP_SIGMA above their surroundings, since
    # non-local means flattens faint stars as if they were grain. The noise is measured on the
    # sky alone: black borders and trees would make it look lower and protect the grain.
    smooth = cv2.fastNlMeansDenoising(np.ascontiguousarray(luma), None, h=LUMA_DENOISE_H,
                                      templateWindowSize=5, searchWindowSize=15).astype(np.float32)
    y = luma.astype(np.float32)
    excess = y - cv2.medianBlur(luma, 7).astype(np.float32)
    noise = _sky_noise(excess, sky)
    lo, hi = STAR_KEEP_SIGMA
    keep = cv2.dilate(np.clip((excess / noise - lo) / (hi - lo), 0.0, 1.0), np.ones((3, 3), np.uint8))
    return np.clip(smooth + keep * (y - smooth) + 0.5, 0, 255).astype(np.uint8)


def row_line_offsets(image):
    # per-pixel offset of the sensor's horizontal lines (float32, rows x columns): in each
    # vertical strip, the median along the row of the pixels' excess over the rows around them,
    # interpolated across strips; cloud and stars are not aligned with a whole strip row
    g = image.astype(np.float32).mean(axis=2) if image.ndim == 3 else image.astype(np.float32)
    h, w = g.shape
    excess = g - cv2.blur(g, (1, ROW_LINE_KERNEL))
    valid = (g > ROW_LINE_GRAY[0]) & (g < ROW_LINE_GRAY[1])
    excess[~valid] = np.nan
    step = ROW_LINE_STRIP_PX // 2
    centres, offsets = [], []
    for x0 in range(0, w, step):
        x1 = min(x0 + ROW_LINE_STRIP_PX, w)
        strip = excess[:, x0:x1]
        enough = valid[:, x0:x1].sum(axis=1) >= (x1 - x0) // 4
        with np.errstate(all='ignore'):
            o = np.nanmedian(np.where(enough[:, None], strip, 0.0), axis=1)
        centres.append((x0 + x1) / 2.0)
        offsets.append(np.nan_to_num(o))
        if x1 == w:
            break
    offsets = np.array(offsets, dtype=np.float32).T                  # rows x strips
    if len(centres) == 1:
        return np.repeat(offsets, w, axis=1)
    xs = np.arange(w, dtype=np.float32)
    idx = np.clip(np.searchsorted(centres, xs) - 1, 0, len(centres) - 2)
    c = np.asarray(centres, dtype=np.float32)
    t = np.clip((xs - c[idx]) / (c[idx + 1] - c[idx]), 0.0, 1.0)
    return offsets[:, idx] * (1.0 - t) + offsets[:, idx + 1] * t


def remove_row_lines(image):
    # image (uint8 BGR) without the sensor's fine horizontal lines
    off = row_line_offsets(image)
    return np.clip(image.astype(np.float32) - off[..., None] + 0.5, 0, 255).astype(np.uint8)


def stretch(image, target, gains, fade=1.0, reference=REFERENCE_BACKGROUND, contrast=0.0, edge_radius=0.0,
            edge_strength=0.0):
    # the displayed frame (uint8 BGR) for image (uint8 BGR); gains apply in linear light;
    # contrast, edge_radius and edge_strength: moonlit_local_contrast and moonlit_edge_dim
    original = image
    image = remove_row_lines(image)
    linear = _TO_LINEAR_LUT[image] * np.asarray(gains, dtype=np.float32)
    encoded = to_encoded(linear)
    luma = encoded @ LUMA_BGR.astype(np.float32)
    lifted = mtf(np.clip((luma - BLACK_POINT) / (1.0 - BLACK_POINT), 0.0, 1.0), np.float32(midtone_for(target, reference)))
    scale = np.where(luma > 1e-4, lifted / np.maximum(luma, 1e-4), 0.0)[..., None]
    out = encoded * scale
    peak = np.maximum(out.max(axis=2, keepdims=True), 1.0)  # a channel over 1 scales all three
    out = np.clip((out / peak) * 255.0 + 0.5, 0, 255).astype(np.uint8)
    out = _calm_colour(out, _sky_pixels(image))
    out = moonlit_edge_dim(moonlit_local_contrast(out, contrast), edge_radius, edge_strength).astype(np.float32)
    original = original.astype(np.float32)
    blended = original + np.float32(fade) * (out - original)
    return np.clip(blended + 0.5, 0, 255).astype(np.uint8)


def _running_background(app_path, bg, now, weight=COLOUR_AVERAGE_WEIGHT):
    # running average of the sky colour across frames, stored in STATE_FILE
    path = os.path.join(app_path, STATE_FILE)
    try:
        with open(path) as f:
            state = json.load(f)
        if 0 <= now - float(state["time"]) <= STATE_MAX_AGE_SECS:
            bg = (1.0 - weight) * np.asarray(state["bg"], dtype=np.float64) + weight * bg
    except (OSError, ValueError, KeyError, TypeError):
        pass
    try:
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"time": now, "bg": [round(float(v), 6) for v in bg]}, f)
        os.replace(tmp, path)
    except OSError as e:
        print("displaystretch: could not save state: " + str(e))
    return bg


def applyToFile(jpg_file_name, app_path, target, neutral_sky=True, sun_alt=None, now=None, moon_brightness=None,
                moonlit_target=None, exposure_scale=1.0, moonlit_contrast=0.0, moonlit_edge_radius=0.0,
                sky_coolness=0.0):
    # stretches the saved frame in place; never raises, leaves the file untouched on failure.
    # target 0 disables it, also under the Moon. exposure_scale: how many times longer than the
    # night target's exposure the frame was exposed (autoexposure moonlit target), so the
    # display brightness does not depend on it. moonlit_contrast (0..1) and moonlit_edge_radius
    # (fraction of the width, 0 = off) apply under the Moon, rising with it like moonlit_target.
    # sky_coolness: see sky_target.
    # Returns True when the file was rewritten.
    try:
        fade = sun_fade(sun_alt)
        if target <= 0 or fade <= 0:
            return False
        image = cv2.imread(jpg_file_name)
        if image is None:
            print("displaystretch: could not read " + jpg_file_name)
            return False
        gains = np.ones(3)
        twilight = sun_alt is not None and sun_alt > TWILIGHT_SUN_ALT
        if neutral_sky or twilight:
            bg = _running_background(app_path, sky_background(image), time.time() if now is None else now,
                                     1.0 if twilight else COLOUR_AVERAGE_WEIGHT)
            if neutral_sky:
                gains = neutral_gains(bg, sky_target(moon_brightness, sky_coolness))
            # in twilight a sky whose colour cannot be balanced is left as captured:
            # stretching it would only brighten the colour cast
            if twilight:
                fade *= neutral_strength(bg)
                if fade <= 0:
                    return False
        moon_w = moonlit_weight(moon_brightness)
        out = stretch(image, stretch_target(target, moonlit_target, moon_brightness), gains, fade,
                      reference_background(exposure_scale), moon_w * moonlit_contrast, moonlit_edge_radius, moon_w)
        root, ext = os.path.splitext(jpg_file_name)
        tmp = root + ".stretch" + ext
        try:
            if not cv2.imwrite(tmp, out, [cv2.IMWRITE_JPEG_QUALITY, JPEG_QUALITY]):
                print("displaystretch: could not write " + tmp)
                return False
            os.replace(tmp, jpg_file_name)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)
        return True
    except Exception as e:
        print("displaystretch.applyToFile failed: " + str(e))
        return False
