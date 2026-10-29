'''
 capture health: how long a capture may take, and whether the camera is failing.

 A capture that writes no image leaves capture_failed.txt in the log folder with the boot
 id of the first failure of the current streak; a good capture removes it. The watchdog
 reboots once per streak: if the Pi has already booted since the streak began, a reboot
 has not fixed the camera and another one will not either. The boot id is used instead of
 timestamps because the clock may not be synced yet right after a boot.
'''

import os

FAILED_FILE = "capture_failed.txt"
BOOT_ID_PATH = "/proc/sys/kernel/random/boot_id"

# a healthy --immediate capture takes about one shutter time plus a few seconds; the
# margin covers camera start-up and encoding while keeping a failing capture shorter
# than the 2-minute night cycle
CAPTURE_TIMEOUT_MARGIN_SECS = 30
# ISP-exposed captures (day and twilight handoff) wait for AGC/AWB to converge
ISP_CAPTURE_TIMEOUT_SECS = 40


def capture_timeout_secs(shutter_secs):
    # seconds a capture may run before it is stopped; shutter_secs is None or 0 when the
    # ISP exposes
    if not shutter_secs:
        return ISP_CAPTURE_TIMEOUT_SECS
    return int(shutter_secs + CAPTURE_TIMEOUT_MARGIN_SECS)


def image_written(path):
    try:
        return os.path.getsize(path) > 0
    except OSError:
        return False


def current_boot_id():
    try:
        with open(BOOT_ID_PATH) as f:
            return f.read().strip() or None
    except OSError:
        return None


def failure_streak_boot_id(log_folder):
    # boot id at the first failure of the current streak, or None
    # an unreadable or damaged file (e.g. NUL bytes after an unclean shutdown) counts as none
    try:
        with open(os.path.join(log_folder, FAILED_FILE), encoding="ascii") as f:
            boot_id = f.read().strip()
    except (OSError, UnicodeDecodeError):
        return None
    return boot_id if boot_id and boot_id.isprintable() else None


def record_failure(log_folder, boot_id=None):
    # keeps the boot id of the first failure of the current streak
    if failure_streak_boot_id(log_folder) is not None:
        return
    boot_id = boot_id if boot_id is not None else current_boot_id()
    if boot_id is None:
        return
    path = os.path.join(log_folder, FAILED_FILE)
    try:
        with open(path, "w") as f:
            f.write(boot_id + "\n")
    except OSError as e:
        print("WARNING: could not write " + path + ": " + str(e))


def clear_failure(log_folder):
    try:
        os.remove(os.path.join(log_folder, FAILED_FILE))
    except OSError:
        pass


def reboot_already_tried(log_folder, boot_id=None):
    # True when the camera is failing and the Pi has booted since the failures began
    streak_boot_id = failure_streak_boot_id(log_folder)
    boot_id = boot_id if boot_id is not None else current_boot_id()
    if streak_boot_id is None or boot_id is None:
        return False
    return boot_id != streak_boot_id
