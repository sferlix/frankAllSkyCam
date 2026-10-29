'''
frankallskycam-calibrate-starmap end to end with a temporary app folder: frame selection
from log/raw_frames, the quality gate, log/starmap.json and the FTP upload.
'''

import datetime
import json
import os
import types

import cv2
import numpy as np
import pytest

from frankAllSkyCam import calibrate_starmap as cs
from frankAllSkyCam import fileManager
from frankAllSkyCam import starmapfit as smf

from test_starmapfit import EPOCH, TRUE, render

CONFIG = """[site]
latitude = 44.75
longitude = 9.29
elevation = 1150
[resolution]
picture_rotation = {rotation}
[ftp]
isFTP = True
FTP_server = ftp.example.org
FTP_login = user
FTP_pass = secret
FTP_uploadFolder = /public_html/sky
"""


@pytest.fixture
def app(tmp_path, monkeypatch):
    (tmp_path / "log" / "raw_frames").mkdir(parents=True)
    (tmp_path / "config.txt").write_text(CONFIG.format(rotation=0))
    monkeypatch.setattr(fileManager, "getConfigFileName", lambda: str(tmp_path / "config.txt"))
    monkeypatch.setattr(fileManager, "getStaticMaskFileName", lambda: str(tmp_path / "static_mask.png"))
    uploads = []
    monkeypatch.setattr(fileManager, "saveToFTP",
                        lambda isFTP, name, server, login, pw, remote: uploads.append((name, remote)) or True)
    return types.SimpleNamespace(dir=tmp_path, uploads=uploads)


def add_frame(app, epoch, **geometry):
    params = dict(TRUE, **geometry)
    img, _ = render(epoch, seed=int(epoch) % 1000, **params)
    stamp = datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc).strftime("%Y%m%d_%H%M")
    path = app.dir / "log" / "raw_frames" / ("skycam_%s%d.jpg" % (stamp, int(epoch)))
    cv2.imwrite(str(path), cv2.cvtColor(img, cv2.COLOR_GRAY2BGR), [cv2.IMWRITE_JPEG_QUALITY, 95])
    return path


def test_writes_and_uploads_starmap_json(app):
    add_frame(app, EPOCH)
    add_frame(app, EPOCH + 2 * 3600)
    assert cs.run([]) == 0
    data = json.loads((app.dir / "log" / "starmap.json").read_text())
    # the settings draw the stars where the camera saw them (VirtualSky's J2000 catalogue
    # shifts latitude, longitude and az slightly from the level camera's values)
    radius = data["horizon_radius"]
    drawn = smf.Fit(cx=data["box"]["left"] + radius, cy=data["box"]["top"] + radius, radius=radius,
                    az=data["az"], latitude=data["latitude"], lon_offset=data["longitude"] - 9.29,
                    orientation=1, rms=0, matched=0, per_frame_matched=[])
    cat = smf.catalogue(EPOCH, 44.75, 9.29, 1150)
    x, y = smf.fit_positions(drawn, cat)
    x0, y0 = smf.project(cat.az, cat.alt, **TRUE)
    assert np.hypot(x - x0, y - y0).max() < 1.0
    assert data["box"]["size"] == pytest.approx(2 * TRUE["radius"], abs=1.0)
    assert data["image"] == {"width": 1024, "height": 768}
    assert data["stars_matched"] >= 40 and data["rms_px"] < 1.5
    assert len(data["frames"]) == 2
    assert [(os.path.normpath(n), r) for n, r in app.uploads] == [(str(app.dir / "log" / "starmap.json"), "/public_html/sky/starmap.json")]


def test_dry_run_never_uploads(app):
    add_frame(app, EPOCH)
    assert cs.run(["--dry-run"]) == 0
    assert (app.dir / "log" / "starmap.json").exists()
    assert app.uploads == []


def test_no_dark_frames(app):
    add_frame(app, EPOCH + 12 * 3600)  # midday
    assert cs.run([]) == 1
    assert not (app.dir / "log" / "starmap.json").exists()


def test_frames_that_disagree_are_refused(app):
    add_frame(app, EPOCH)
    add_frame(app, EPOCH + 2 * 3600, rotation=TRUE["rotation"] + 4)
    assert cs.run([]) == 1
    assert not (app.dir / "log" / "starmap.json").exists()
    assert app.uploads == []


def test_mirrored_frames_are_refused(app):
    add_frame(app, EPOCH, orientation=-1)
    assert cs.run([]) == 1
    assert not (app.dir / "log" / "starmap.json").exists()


def test_rotated_pictures_are_refused(app):
    (app.dir / "config.txt").write_text(CONFIG.format(rotation=90))
    add_frame(app, EPOCH)
    assert cs.run([]) == 1


def test_upload_failure_keeps_the_local_file(app, monkeypatch):
    monkeypatch.setattr(fileManager, "saveToFTP", lambda *a: False)
    add_frame(app, EPOCH)
    assert cs.run([]) == 1
    assert (app.dir / "log" / "starmap.json").exists()
