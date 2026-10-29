'''
Fits this camera's sky geometry from the stars in night frames and converts it to the
settings of a VirtualSky star map (polar projection) drawn over the image.

VirtualSky draws a zenithal equidistant map: a star at altitude alt and azimuth az lands
at distance radius * (90 - alt) / 90 from the map centre, east on the left. A level camera
is that map centred on the zenith; a tilted camera is the same map centred on its optical
axis, which VirtualSky draws as the zenith of a nearby latitude and longitude. The fit
therefore finds VirtualSky's own settings: latitude, longitude offset from the site, az
(map rotation), and the centre and radius of the horizon circle in the image.

Steps: a blind search for a level camera (centre, radius, rotation, orientation), then
least squares on the six VirtualSky settings with VirtualSky's J2000 star positions and
its sidereal time formula, so the website draws exactly the fitted model. A mirrored frame
(east on the right, orientation -1) is found by the search but cannot be drawn by VirtualSky.

numpy and OpenCV only.
'''

import datetime
import math
from collections import namedtuple

import cv2
import ephem
import ephem.stars
import numpy as np

CATALOGUE_MAX_MAG = 3.0
CATALOGUE_MIN_ALT = 8.0
SEARCH_MAX_MAG = 2.5          # brightest objects only during the blind search
SEARCH_DETECTIONS = 150       # brightest detections used by the blind search
DETECT_SIGMA = 6.0
DETECT_MAX_STARS = 400
SEARCH_ROTATION_STEP = 1.5    # degrees
SEARCH_RADIUS_RANGE = (0.35, 0.65, 0.01)  # fraction of the image width: start, stop, step
SEARCH_CENTRE_RANGE = 0.12    # centre searched within this fraction of the width around the image centre
SEARCH_BIN = 8                # px, voting bin for the centre
MATCH_TOLERANCES = (7.0, 6.0, 5.0, 4.0)        # px, shrinking match radius, level refinement
TILT_TOLERANCES = (10.0, 8.0, 6.0, 5.0, 4.0)   # px, shrinking match radius, VirtualSky refinement

# ra, dec: J2000 degrees (VirtualSky's catalogue); lst: VirtualSky's local sidereal time at
# the site longitude, degrees; site_lat: the site latitude
Catalogue = namedtuple("Catalogue", "names az alt mag ra dec lst site_lat")
# VirtualSky settings: az (map rotation), latitude, lon_offset (added to the site longitude)
Fit = namedtuple("Fit", "cx cy radius az latitude lon_offset orientation rms matched per_frame_matched")


def detect_stars(gray, exclude=None):
    '''
    Returns (xy, strength): sub-pixel positions (N, 2) of local maxima above DETECT_SIGMA
    times the residual noise after removing the background, brightest first, at most
    DETECT_MAX_STARS. exclude: optional mask, pixels at 255 are ignored.
    '''
    g = gray.astype(np.float32)
    bg = cv2.medianBlur(gray, 15).astype(np.float32)
    d = g - bg
    valid = np.ones(d.shape, bool)
    valid[:3, :] = valid[-3:, :] = valid[:, :3] = valid[:, -3:] = False
    if exclude is not None:
        valid &= exclude != 255
    sigma = float(np.std(d[valid])) or 1.0
    peaks = (d == cv2.dilate(d, np.ones((5, 5), np.uint8))) & (d > DETECT_SIGMA * sigma) & valid
    ys, xs = np.nonzero(peaks)
    strength = d[ys, xs]
    order = np.argsort(-strength)[:DETECT_MAX_STARS]
    ys, xs, strength = ys[order], xs[order], strength[order]
    # centroid of the 3x3 neighbourhood above the background
    ox, oy = np.meshgrid([-1, 0, 1], [-1, 0, 1])
    w = np.clip(d[ys[:, None, None] + oy, xs[:, None, None] + ox], 0, None)
    tot = w.sum(axis=(1, 2))
    tot[tot == 0] = 1
    x = xs + (w * ox).sum(axis=(1, 2)) / tot
    y = ys + (w * oy).sum(axis=(1, 2)) / tot
    return np.c_[x, y], strength


def virtualsky_lst(epoch_utc, lon):
    '''Local sidereal time in degrees, computed as VirtualSky.astronomicalTimes does.'''
    when = datetime.datetime.fromtimestamp(epoch_utc, datetime.timezone.utc)
    jd = epoch_utc / 86400.0 + 2440587.5
    t = (math.floor(jd - 0.5) + 0.5 - 2451545.0) / 36525.0
    t0 = (6.697374558 + 2400.051336 * t + 0.000025862 * t * t) % 24
    ut = when.hour + when.minute / 60.0 + (when.second + when.microsecond / 1e6) / 3600.0
    gst = (t0 + ut * 1.002737909) % 24
    return ((gst + lon / 15.0) % 24) * 15.0


def catalogue(epoch_utc, lat, lon, elevation):
    '''Bright stars and naked-eye planets above CATALOGUE_MIN_ALT at epoch_utc (no refraction).'''
    site = ephem.Observer()
    site.lat, site.lon, site.elevation = str(lat), str(lon), float(elevation)
    site.date = ephem.Date(datetime.datetime.fromtimestamp(epoch_utc, datetime.timezone.utc).replace(tzinfo=None))
    site.pressure = 0
    bodies = [ephem.star(name) for name in ephem.stars.stars]
    bodies += [ephem.Venus(), ephem.Mars(), ephem.Jupiter(), ephem.Saturn()]
    rows = []
    for body in bodies:
        body.compute(site)
        alt = math.degrees(body.alt)
        if alt > CATALOGUE_MIN_ALT and body.mag < CATALOGUE_MAX_MAG:
            rows.append((body.name, math.degrees(body.az), alt, body.mag,
                         math.degrees(body.a_ra), math.degrees(body.a_dec)))
    names, az, alt, mag, ra, dec = zip(*rows) if rows else ((),) * 6
    arr = lambda v: np.array(v, float)
    return Catalogue(list(names), arr(az), arr(alt), arr(mag), arr(ra), arr(dec),
                     virtualsky_lst(epoch_utc, lon), float(lat))


def project(az, alt, cx, cy, radius, rotation, orientation=1):
    '''Level camera: pixel position of apparent (az, alt), rotation = 180 - VirtualSky az.'''
    r = radius * (90.0 - np.asarray(alt, float)) / 90.0
    a = np.radians(np.asarray(az, float) + rotation)
    return cx - orientation * r * np.sin(a), cy - r * np.cos(a)


def _virtualsky_xy(ra, dec, lst, p):
    # VirtualSky polar map for settings p = (latitude, lon_offset, az, cx, cy, radius)
    lat, lon_offset, az_setting, cx, cy, radius = p
    ha = np.radians(lst + lon_offset - ra)
    d, l = np.radians(dec), math.radians(lat)
    alt = np.degrees(np.arcsin(np.sin(d) * math.sin(l) + np.cos(d) * math.cos(l) * np.cos(ha)))
    az = np.degrees(np.arctan2(-np.cos(d) * np.sin(ha), np.sin(d) * math.cos(l) - np.cos(d) * math.sin(l) * np.cos(ha)))
    return project(az, alt, cx, cy, radius, 180.0 - az_setting)


def fit_positions(fit, cat):
    '''Pixel positions of the catalogue objects as the website's star map draws them.'''
    return _virtualsky_xy(cat.ra, cat.dec, cat.lst,
                          (fit.latitude, fit.lon_offset, fit.az, fit.cx, fit.cy, fit.radius))


def _search(xy, cat, width, height):
    # blind search: for every orientation, radius and rotation the catalogue pattern around
    # the zenith is fixed, and each (catalogue object, detection) pair votes for a centre;
    # the hypothesis with the most votes in a 2x2-bin cell wins
    keep = cat.mag <= SEARCH_MAX_MAG
    if keep.sum() < 8:
        keep = np.argsort(cat.mag)[:15]
    az, alt = cat.az[keep], cat.alt[keep]
    det = xy[:SEARCH_DETECTIONS]
    rotations = np.arange(0.0, 360.0, SEARCH_ROTATION_STEP)
    lo, hi, step = SEARCH_RADIUS_RANGE
    radii = np.arange(lo, hi + step / 2, step) * width
    half = SEARCH_CENTRE_RANGE * width
    x0, y0 = width / 2.0 - half, height / 2.0 - half
    nb = int(math.ceil(2 * half / SEARCH_BIN))
    a = np.radians(az[None, :] + rotations[:, None])           # (rot, cat)
    z = (90.0 - alt) / 90.0
    best = (-1, None)
    for orientation in (1, -1):
        for radius in radii:
            u = -orientation * radius * z * np.sin(a)          # offsets from the centre
            v = -radius * z * np.cos(a)
            cxs = det[None, None, :, 0] - u[:, :, None]        # (rot, cat, det)
            cys = det[None, None, :, 1] - v[:, :, None]
            bx = np.floor((cxs - x0) / SEARCH_BIN).astype(np.int64)
            by = np.floor((cys - y0) / SEARCH_BIN).astype(np.int64)
            ok = (bx >= 0) & (bx < nb) & (by >= 0) & (by < nb)
            rot_idx = np.broadcast_to(np.arange(len(rotations))[:, None, None], ok.shape)
            idx = (rot_idx[ok] * nb + bx[ok]) * nb + by[ok]
            votes = np.bincount(idx, minlength=len(rotations) * nb * nb).reshape(len(rotations), nb, nb)
            cells = votes[:, :-1, :-1] + votes[:, 1:, :-1] + votes[:, :-1, 1:] + votes[:, 1:, 1:]
            k = int(np.argmax(cells))
            if cells.flat[k] > best[0]:
                ri, i, j = np.unravel_index(k, cells.shape)
                best = (int(cells.flat[k]), (x0 + (i + 1) * SEARCH_BIN, y0 + (j + 1) * SEARCH_BIN,
                                             float(radius), float(rotations[ri]), orientation))
    return best[1]


def _nearest(x, y, xy):
    d = np.hypot(x[:, None] - xy[None, :, 0], y[:, None] - xy[None, :, 1])
    j = np.argmin(d, axis=1)
    return d[np.arange(len(j)), j], j


def _least_squares(residuals, p, steps):
    # Gauss-Newton with a numeric Jacobian
    for _ in range(8):
        r0 = residuals(p)
        jac = np.empty((len(r0), len(p)))
        for k, h in enumerate(steps):
            dq = np.zeros(len(p))
            dq[k] = h
            jac[:, k] = (residuals(p + dq) - r0) / h
        step = np.linalg.lstsq(jac, -r0, rcond=None)[0]
        p = p + step
        if np.abs(step).max() < 1e-5:
            break
    return p


def _refine(frames, positions, p, tolerances, steps):
    # least squares on p over the matched pairs of all frames, re-matching with a shrinking
    # tolerance; positions(cat, p) -> (x, y)
    p = np.array(p, float)
    for tol in tolerances:
        sel, target = [], []
        for xy, cat in frames:
            x, y = positions(cat, p)
            dist, j = _nearest(x, y, xy)
            ok = dist <= tol
            sel.append(ok)
            target.append(xy[j[ok]])
        if sum(int(ok.sum()) for ok in sel) < len(p):
            break
        target = np.concatenate(target)

        def residuals(q):
            xs, ys = [], []
            for (xy, cat), ok in zip(frames, sel):
                x, y = positions(cat, q)
                xs.append(x[ok])
                ys.append(y[ok])
            return np.r_[np.concatenate(xs) - target[:, 0], np.concatenate(ys) - target[:, 1]]

        p = _least_squares(residuals, p, steps)
    per_frame, sq = [], []
    for xy, cat in frames:
        dist, _ = _nearest(*positions(cat, p), xy)
        ok = dist <= tolerances[-1]
        per_frame.append(int(ok.sum()))
        sq.append(dist[ok] ** 2)
    sq = np.concatenate(sq)
    rms = float(np.sqrt(sq.mean())) if len(sq) else float("inf")
    return p, rms, per_frame


def _refine_virtualsky(frames, start):
    p, rms, per_frame = _refine(
        frames, lambda cat, q: _virtualsky_xy(cat.ra, cat.dec, cat.lst, q),
        (start.latitude, start.lon_offset, start.az, start.cx, start.cy, start.radius),
        TILT_TOLERANCES, (1e-3, 1e-3, 1e-3, 1e-2, 1e-2, 1e-2))
    return Fit(float(p[3]), float(p[4]), float(p[5]), float(p[2] % 360.0), float(p[0]), float(p[1]),
               1, rms, int(sum(per_frame)), per_frame)


def fit_frame(xy, cat, width, height):
    '''Blind search and refinement on one frame. Returns a Fit, or None without a usable match.'''
    if len(xy) < 4 or len(cat.az) < 4:
        return None
    start = _search(xy, cat, width, height)
    if start is None:
        return None
    orientation = start[4]
    p, rms, per_frame = _refine([(xy, cat)], lambda c, q: project(c.az, c.alt, *q, orientation),
                                start[:4], MATCH_TOLERANCES, (0.01, 0.01, 0.01, 0.001))
    level = Fit(float(p[0]), float(p[1]), float(p[2]), float((180.0 - p[3]) % 360.0), cat.site_lat, 0.0,
                orientation, rms, int(sum(per_frame)), per_frame)
    if orientation != 1:
        return level
    return _refine_virtualsky([(xy, cat)], level)


def fit_joint(frames, start):
    '''Refines the VirtualSky settings over several frames [(xy, catalogue)], from a Fit.'''
    return _refine_virtualsky(frames, start)


def to_virtualsky(fit, lon):
    '''Settings for a VirtualSky polar map in a square box of 2 * radius image pixels.'''
    return {
        "latitude": round(fit.latitude, 3),
        "longitude": round(lon + fit.lon_offset, 3),
        "az": round(fit.az % 360.0, 2),
        "box": {"left": round(fit.cx - fit.radius, 1), "top": round(fit.cy - fit.radius, 1),
                "size": round(2 * fit.radius, 1)},
        "horizon_radius": round(fit.radius, 1),
    }
