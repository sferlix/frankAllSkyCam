'''
CLI tool: calibrates the VirtualSky star map shown over the sky image on the website.
Fits the camera geometry from the stars in the recent dark frames of log/raw_frames,
using the site latitude, longitude and elevation from config.txt, writes the star-map
settings to log/starmap.json and uploads it as starmap.json to FTP_uploadFolder, next
to the image. Installed as the console script frankallskycam-calibrate-starmap; run it
again whenever the camera is moved or rotated.

Usage: frankallskycam-calibrate-starmap [--dry-run] [--frames N]
'''

import argparse
import datetime
import glob
import json
import os
import re
import sys
from configparser import ConfigParser

import cv2
from PIL import Image

from frankAllSkyCam import fileManager, rawframes, skyprojection, staticmask, starmapfit

STARMAP_FILE = "log/starmap.json"
REMOTE_NAME = "starmap.json"
MAX_SUN_ALT = -12.0         # frames taken with the sun higher are skipped
MAX_CANDIDATES = 30         # newest dark frames fitted (about 10 s each on a Pi 4)
MIN_FRAME_MATCHED = 10      # a frame's own fit needs this many matched objects to be used
MIN_MATCHED = 20            # quality gate on the joint fit
MAX_RMS_PX = 4.0
MIN_KEPT_FRACTION = 0.7     # each frame must keep this share of its own matches under the joint fit

# file names are skycam_YYYYMMDD_HHMM<10-digit unix epoch> (fileManager.getOutputFileName)
FRAME_NAME_RE = re.compile(r"skycam_\d{8}_\d{4}(\d{10})")
EXIF_IFD = 0x8769
EXIF_EXPOSURE_TIME = 33434


def _mid_exposure_epoch(path, epoch):
    # the file name holds the capture start; the stars are where they were mid-exposure
    try:
        exposure = float(Image.open(path).getexif().get_ifd(EXIF_IFD).get(EXIF_EXPOSURE_TIME, 0))
    except Exception:
        exposure = 0.0
    return epoch + exposure / 2.0


def _dark_frames(app_path, lat, lon, elevation):
    frames = []
    for path in sorted(glob.glob(os.path.join(app_path, rawframes.RAW_DIR, "skycam_*.jpg"))):
        m = FRAME_NAME_RE.search(os.path.basename(path))
        if not m:
            continue
        epoch = int(m.group(1))
        when = datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc)
        if skyprojection.sun_alt_az(when, lat, lon, elevation)[0] <= MAX_SUN_ALT:
            frames.append((path, epoch))
    return frames[-MAX_CANDIDATES:]


def _fit_frames(frames, lat, lon, elevation, mask_path):
    results = []  # (fit, path, xy, catalogue, shape)
    for path, epoch in frames:
        gray = cv2.imread(path, cv2.IMREAD_GRAYSCALE)
        if gray is None:
            print("  skipped " + os.path.basename(path) + ": cannot be read")
            continue
        exclude = staticmask.get_static_mask(gray.shape, mask_path)
        xy, _ = starmapfit.detect_stars(gray, exclude)
        cat = starmapfit.catalogue(_mid_exposure_epoch(path, epoch), lat, lon, elevation)
        fit = starmapfit.fit_frame(xy, cat, gray.shape[1], gray.shape[0])
        if fit is None or fit.matched < MIN_FRAME_MATCHED:
            print("  skipped " + os.path.basename(path) + ": too few stars matched (cloud?)")
            continue
        print("  %s: %d stars matched, %.1f px" % (os.path.basename(path), fit.matched, fit.rms))
        results.append((fit, path, xy, cat, gray.shape))
    return results


def _quality_problems(joint, selected):
    problems = []
    if any(r[0].orientation != 1 for r in selected):
        problems.append("the image is mirrored (east on the right): VirtualSky cannot draw a mirrored map")
    if joint.matched < MIN_MATCHED:
        problems.append("only %d stars matched (need %d)" % (joint.matched, MIN_MATCHED))
    if joint.rms > MAX_RMS_PX:
        problems.append("average error %.1f px (limit %.1f)" % (joint.rms, MAX_RMS_PX))
    for (fit, path, _, _, _), kept in zip(selected, joint.per_frame_matched):
        if kept < MIN_KEPT_FRACTION * fit.matched:
            problems.append("%s disagrees with the other frames (%d of its %d stars match the joint fit)"
                            % (os.path.basename(path), kept, fit.matched))
    return problems


def _package_version():
    try:
        from importlib.metadata import version
        return version("frankAllSkyCam")
    except Exception:
        return ""


def _write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


def run(argv):
    parser = argparse.ArgumentParser(prog="frankallskycam-calibrate-starmap",
                                     description="Calibrate the website star map from the stars in recent night frames.")
    parser.add_argument("--dry-run", action="store_true", help="write log/starmap.json but do not upload it")
    parser.add_argument("--frames", type=int, default=5, help="number of best frames fitted together (default 5)")
    args = parser.parse_args(argv)

    config_path = fileManager.getConfigFileName()
    app_path = os.path.dirname(config_path)
    config = ConfigParser()
    config.read(config_path)
    lat = config.getfloat("site", "latitude")
    lon = config.getfloat("site", "longitude")
    elevation = config.getfloat("site", "elevation", fallback=0.0)
    if config.getint("resolution", "picture_rotation", fallback=0) != 0:
        print("ERROR: [resolution] picture_rotation is not 0: the uploaded image is rotated after the "
              "raw frames are saved, so a calibration from them would not match it.")
        return 1

    frames = _dark_frames(app_path, lat, lon, elevation)
    if not frames:
        print("ERROR: no dark frames (sun below %.0f deg) in %s. One frame is kept every %d minutes "
              "at night; try again after a clear night." % (MAX_SUN_ALT, os.path.join(app_path, rawframes.RAW_DIR),
                                                           rawframes.INTERVAL_MINUTES))
        return 1
    print("Fitting %d dark frame(s) for latitude %s, longitude %s..." % (len(frames), lat, lon))
    results = _fit_frames(frames, lat, lon, elevation, fileManager.getStaticMaskFileName())
    if not results:
        print("ERROR: no frame had enough stars to fit; try again after a clear night.")
        return 1

    shape = results[0][4]
    results = [r for r in results if r[4] == shape]
    results.sort(key=lambda r: -r[0].matched)
    selected = results[:max(1, args.frames)]
    joint = starmapfit.fit_joint([(r[2], r[3]) for r in selected], selected[0][0])
    print("Joint fit over %d frame(s): centre %.1f, %.1f  radius %.1f  az %.2f  latitude %.3f  "
          "longitude %+.3f from the site, %d stars matched, %.2f px average error"
          % (len(selected), joint.cx, joint.cy, joint.radius, joint.az, joint.latitude, joint.lon_offset,
             joint.matched, joint.rms))

    problems = _quality_problems(joint, selected)
    if problems:
        print("ERROR: calibration refused, nothing written:")
        for p in problems:
            print("  - " + p)
        return 1

    data = starmapfit.to_virtualsky(joint, lon)
    data.update({
        "image": {"width": int(shape[1]), "height": int(shape[0])},
        "rms_px": round(joint.rms, 2),
        "stars_matched": joint.matched,
        "frames": [os.path.basename(r[1]) for r in selected],
        "calibrated_utc": datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat(),
        "version": _package_version(),
    })
    out_path = os.path.join(app_path, STARMAP_FILE)
    if os.path.isfile(out_path):
        try:
            with open(out_path) as f:
                old = json.load(f)
            print("Previous: az %s, box %s (%s)" % (old.get("az"), old.get("box"), old.get("calibrated_utc")))
        except (OSError, ValueError):
            pass
    _write_json(out_path, data)
    print("Star map: az %.2f, box left %.1f top %.1f size %.1f -> %s"
          % (data["az"], data["box"]["left"], data["box"]["top"], data["box"]["size"], out_path))

    if args.dry_run:
        print("Dry run: not uploaded.")
        return 0
    if not config.getboolean("ftp", "isFTP", fallback=False):
        print("isFTP is False in config.txt: not uploaded.")
        return 0
    remote = config.get("ftp", "FTP_uploadFolder").rstrip("/") + "/" + REMOTE_NAME
    if not fileManager.saveToFTP(True, out_path, config.get("ftp", "FTP_server"), config.get("ftp", "FTP_login"),
                                 config.get("ftp", "FTP_pass"), remote):
        print("ERROR: upload failed; " + out_path + " is kept, run again to retry.")
        return 1
    print("Uploaded to " + remote)
    return 0


def main():
    sys.exit(run(sys.argv[1:]))


if __name__ == "__main__":
    main()
