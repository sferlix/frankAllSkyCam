'''
Unit tests for capturehealth: the capture timeout, the failure-streak file written when a
capture leaves no image, and the watchdog's reboot-once-per-streak decision.
'''

from frankAllSkyCam import capturehealth


def test_timeout_for_fixed_shutter_is_the_shutter_plus_margin():
    assert capturehealth.capture_timeout_secs(60) == 90
    assert capturehealth.capture_timeout_secs(0.5) == 30


def test_timeout_for_isp_exposed_capture():
    assert capturehealth.capture_timeout_secs(None) == capturehealth.ISP_CAPTURE_TIMEOUT_SECS
    assert capturehealth.capture_timeout_secs(0) == capturehealth.ISP_CAPTURE_TIMEOUT_SECS


def test_failing_night_captures_fit_the_two_minute_cycle():
    # while the camera fails every cycle, each run holds the camera lock for the SQM read,
    # the whole timeout and up to one 5 s lock retry; that must stay under the cycle or the
    # queued runs fall further behind until the 90 s lock wait kills a capture
    sqm_read_secs = 2
    lock_retry_secs = 5
    assert sqm_read_secs + capturehealth.capture_timeout_secs(60) + lock_retry_secs < 120


def test_failing_day_captures_fit_the_one_minute_cycle():
    lock_retry_secs = 5
    assert capturehealth.capture_timeout_secs(None) + lock_retry_secs < 60


def test_image_written(tmp_path):
    jpg = tmp_path / "a.jpg"
    assert not capturehealth.image_written(str(jpg))
    jpg.write_bytes(b"")
    assert not capturehealth.image_written(str(jpg))
    jpg.write_bytes(b"\xff\xd8")
    assert capturehealth.image_written(str(jpg))


def test_failure_streak_keeps_the_first_boot_id(tmp_path):
    capturehealth.record_failure(str(tmp_path), boot_id="boot-a")
    capturehealth.record_failure(str(tmp_path), boot_id="boot-b")

    assert capturehealth.failure_streak_boot_id(str(tmp_path)) == "boot-a"


def test_good_capture_clears_the_streak(tmp_path):
    capturehealth.record_failure(str(tmp_path), boot_id="boot-a")
    capturehealth.clear_failure(str(tmp_path))

    assert capturehealth.failure_streak_boot_id(str(tmp_path)) is None
    capturehealth.clear_failure(str(tmp_path))  # no file: no error


def test_reboot_allowed_when_the_camera_is_not_failing(tmp_path):
    assert not capturehealth.reboot_already_tried(str(tmp_path), boot_id="boot-a")


def test_first_reboot_of_a_streak_is_allowed(tmp_path):
    # still the boot the failures began in: one reboot may clear a stuck camera
    capturehealth.record_failure(str(tmp_path), boot_id="boot-a")

    assert not capturehealth.reboot_already_tried(str(tmp_path), boot_id="boot-a")


def test_no_second_reboot_once_failures_outlast_a_reboot(tmp_path):
    capturehealth.record_failure(str(tmp_path), boot_id="boot-a")

    assert capturehealth.reboot_already_tried(str(tmp_path), boot_id="boot-b")


def test_unknown_boot_id_never_blocks_a_reboot(tmp_path, monkeypatch):
    capturehealth.record_failure(str(tmp_path), boot_id="boot-a")
    monkeypatch.setattr(capturehealth, "BOOT_ID_PATH", str(tmp_path / "missing"))

    assert not capturehealth.reboot_already_tried(str(tmp_path))


def test_unknown_boot_id_records_no_streak(tmp_path, monkeypatch):
    monkeypatch.setattr(capturehealth, "BOOT_ID_PATH", str(tmp_path / "missing"))

    capturehealth.record_failure(str(tmp_path))

    assert capturehealth.failure_streak_boot_id(str(tmp_path)) is None


def test_corrupt_streak_file_is_replaced_by_the_next_failure(tmp_path):
    (tmp_path / capturehealth.FAILED_FILE).write_bytes(b"\xff\xfe")

    assert capturehealth.failure_streak_boot_id(str(tmp_path)) is None
    capturehealth.record_failure(str(tmp_path), boot_id="boot-a")

    assert capturehealth.failure_streak_boot_id(str(tmp_path)) == "boot-a"


def test_nul_damaged_streak_file_counts_as_none(tmp_path):
    (tmp_path / capturehealth.FAILED_FILE).write_bytes(b"\x00\x00\x00")

    assert capturehealth.failure_streak_boot_id(str(tmp_path)) is None


def test_empty_streak_file_never_blocks_a_reboot(tmp_path):
    (tmp_path / capturehealth.FAILED_FILE).write_text("")

    assert not capturehealth.reboot_already_tried(str(tmp_path), boot_id="boot-b")
