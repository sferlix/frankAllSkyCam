'''
 this file will install the crontab jobs to make
 everything working
'''

import datetime
import time
import traceback
from datetime import datetime, timedelta
from frankAllSkyCam import fileManager
import sys
import math
import os
import subprocess
from importlib import resources  # Python 3.7+
from configparser import ConfigParser
import socket
import ephem

config = ConfigParser()
configFileName = fileManager.getConfigFileName()
config.read(configFileName)

latitude  = config['site']['latitude']
longitude = config['site']['longitude']
timeZone = str(config['site']['time_zone'])

appPath = os.path.expanduser("~") + "/frankAllSkyCam/"
logFolder = appPath + str(config['system']['logFolder'])

# minutes between night captures. A night cycle holds the camera for the exposure (up to
# esp_secs) plus about 1 s, and about 11 s more when the pseudo-SQM is measured, so 1 needs
# esp_secs <= 50 and [sqm] sqm_interval_minutes above 1.
night_interval_minutes = min(max(config.getint('exposure', 'night_interval_minutes', fallback=2), 1), 59)
_esp_secs = config.getfloat('exposure', 'esp_secs', fallback=60.0)
if _esp_secs + 10 > night_interval_minutes * 60:
    print("WARNING: esp_secs = %g leaves no room in a %d-minute night interval; captures will "
          "queue behind the camera lock" % (_esp_secs, night_interval_minutes))

# tags every cron line this script writes, so readCrontab() replaces exactly its own lines
# on a rerun and leaves unrelated user entries alone
MARKER = "#frankAllSkyCam-managed"

# this script reruns itself weekly (Monday 12:07, by day); each run plans the capture hours for
# WINDOW_DAYS days, so the schedule always covers the days until the next run
SELF_SCHEDULE = "7 12 * * 1"
WINDOW_DAYS = 8
# the night (every night_interval_minutes) begins when the Sun reaches this altitude
NIGHT_SUN_ALT = '-12'
CAPTURE_JOB = "python3 -m frankAllSkyCam >"

def _captureLines(mat, ser, night_interval, log_folder):
    # capture schedule: every minute from hour mat to hour ser-1 (day), every night_interval
    # minutes from ser to mat-1 (night). The edges are guarded so an extreme-latitude dawn/dusk
    # can't produce an invalid range like "0--1" (crontab rejects the whole file).
    job = " python3 -m frankAllSkyCam >" + log_folder + "/capture.log 2>&1 " + MARKER + "\n"
    night = "*/" + str(night_interval)
    lines = []
    if mat <= ser - 1:
        lines.append("*/1 " + str(mat) + "-" + str(min(ser, 24) - 1) + " * * *" + job)
    if ser <= 23:
        lines.append(night + " " + str(ser) + "-23 * * *" + job)
    if mat >= 1:
        lines.append(night + " 0-" + str(mat - 1) + " * * * " + job)
    return lines


def _localMinutes(ephem_date):
    t = ephem.localtime(ephem_date)
    return t.hour * 60 + t.minute


def _duskDawnDays(lat, lon, start, days):
    # for each of days days from start (a date): ("night", dusk, dawn) in local minutes of the
    # day, ("none",) when the Sun stays above NIGHT_SUN_ALT, ("all",) when it stays below
    result = []
    for k in range(days):
        day = start + timedelta(days=k)
        site = ephem.Observer()
        site.lat = lat
        site.lon = lon
        site.horizon = NIGHT_SUN_ALT
        site.date = ephem.Date(datetime(day.year, day.month, day.day, 12))
        try:
            dusk = site.next_setting(ephem.Sun())
            site.date = dusk
            dawn = site.next_rising(ephem.Sun())
            result.append(("night", _localMinutes(dusk), _localMinutes(dawn)))
        except ephem.AlwaysUpError:
            result.append(("none",))
        except ephem.NeverUpError:
            result.append(("all",))
    return result


def _nightHours(days):
    # (mat, ser) for _captureLines covering every day in days (see _duskDawnDays): the night
    # starts on the hour before the earliest dusk and ends on the hour after the latest dawn,
    # so a long night exposure never runs in the every-minute schedule. ser 24: night starts
    # at midnight; (0, 24): no night at all; (0, 0): night all day.
    if any(d[0] == "all" for d in days):
        return 0, 0
    nights = [d for d in days if d[0] == "night"]
    if not nights:
        return 0, 24
    # a dusk before noon is after midnight, at the end of the same evening
    ser = min(min(d[1] if d[1] >= 720 else d[1] + 1440 for d in nights) // 60, 24)
    mat = min(-(-max(d[2] for d in nights) // 60), ser)
    return mat, ser


def _existingSchedule(lines, command):
    # the five schedule fields of the active (not commented-out) line running command, or None
    for line in lines:
        if not line.lstrip().startswith("#") and command in line:
            return " ".join(line.split()[:5])
    return None


def _capturePaused(lines):
    # True while the capture job is commented out (pauseCaptureJobs, a dark-frame session)
    return any(line.lstrip().startswith("#") and CAPTURE_JOB in line for line in lines)


def getTimes():

    try:
       current = _currentCrontabLines()
       if _capturePaused(current):
          print("capture jobs are paused (dark-frame session?) - crontab left unchanged")
          return

       mat, ser = _nightHours(_duskDawnDays(latitude, longitude, datetime.now().date(), WINDOW_DAYS))
       extraDataJob = appPath + "tools/generateExtraData.py"
       extraDataSchedule = _existingSchedule(current, extraDataJob) or "*/5 * * * *"

       linesToAdd = readCrontab()

       try:
           with open('./AllSkyCrontab.txt', 'w') as f:
              for element in linesToAdd:
                  f.write(element)

              for line in _captureLines(mat, ser, night_interval_minutes, logFolder):
                 f.write(line)
              f.write("*/15 * * * * python3 -m frankAllSkyCam.watchDog >" + logFolder + "/watchdog.log 2>&1 " + MARKER + "\n")
              # generateExtraData.py lives in ~/frankAllSkyCam/tools/ (user-editable, not replaced by
              # upgrades), so it is invoked by absolute path rather than -m. It also switches the
              # dew heater.
              f.write(extraDataSchedule + " python3 " + extraDataJob + " >" + logFolder + "/generateExtraData.log 2>&1 " + MARKER + "\n")
              f.write("0 1 * * * python3 -m frankAllSkyCam.allskycamdelete >" + logFolder + "/allskycamdelete.log 2>&1 " + MARKER + "\n")
              f.write("50 7 * * * python3 -m frankAllSkyCam.startrail >" + logFolder + "/startrail.log 2>&1 " + MARKER + "\n")
              f.write("0 8 * * * python3 -m frankAllSkyCam.timelapse >" + logFolder + "/timelapse.log 2>&1 " + MARKER + "\n")
              f.write("0 */6 * * * python3 -m frankAllSkyCam.calculateEphem >" + logFolder + "/calculateEphem.log 2>&1 " + MARKER + "\n")
              f.write(SELF_SCHEDULE + " python3 -m frankAllSkyCam.crontab >" + logFolder + "/crontab.log 2>&1 " + MARKER + "\n")
              f.close()

              # install the new file directly: crontab replaces the whole crontab atomically and
              # rejects a malformed file, so a bad file leaves the previous crontab in place
              os.system("crontab ./AllSkyCrontab.txt")
              os.system("rm ./AllSkyCrontab.txt")

       except Exception as e:
           print("error while creating crontab: " + str(e))
           print(traceback.format_exc())

    except Exception as e:
       print("type error: " + str(e))
       print(traceback.format_exc())
    return

def _is_legacy_line(line):
    # migration: recognizes lines written before MARKER existed ("-m frankAllSkyCam" and this
    # install's own generateExtraData.py path)
    return ("-m frankAllSkyCam" in line
            or (appPath + "tools/generateExtraData.py") in line
            or line.startswith("#Crontab generated by frankAllSkyCam"))

def readCrontab():
    os.system("crontab -l > " + "./prev_crontab.txt")
    file1 = open('./prev_crontab.txt', 'r')
    count = 0
    crontabLines = ['#Crontab generated by frankAllSkyCam ' + MARKER + '\n']
    while True:
        count += 1

        # Get next line from file
        line = file1.readline()
        # end of file is reached
        if not line:
            break

        if MARKER not in line and not _is_legacy_line(line):
            # keep this line: it isn't one of ours. Only MARKER lines (and legacy lines, see
            # _is_legacy_line) are replaced.
            crontabLines.append(line)


    file1.close()
    os.system("rm ./prev_crontab.txt")
    return crontabLines


# substrings of the cron lines that must be paused during exclusive camera access
# (e.g. capturedarks.py); other jobs (allskycamdelete, startrail, timelapse,
# calculateEphem, generateExtraData) keep running:
#   - the capture job ("python3 -m frankAllSkyCam >"; the trailing " >" keeps it from
#     matching "-m frankAllSkyCam.watchDog"), which would race for the camera
#   - the watchdog ("-m frankAllSkyCam.watchDog"), which reboots the Pi when no new
#     frame appeared within rebootAfter minutes: a long session would trigger it
PAUSABLE_JOB_SUBSTRINGS = ("python3 -m frankAllSkyCam >", "-m frankAllSkyCam.watchDog")


def _currentCrontabLines():
    '''Returns the current real crontab as a list of lines, or [] if none is installed yet.'''
    result = subprocess.run(["crontab", "-l"], capture_output=True, text=True)
    if result.returncode != 0:
        return []
    return result.stdout.splitlines(keepends=True)


def _installCrontabLines(lines):
    # same temp file + `crontab <file>` pattern as getTimes(): a malformed file is
    # rejected as a whole, so this fails safe
    tmp_path = appPath + "_tmp_crontab_install.txt"
    with open(tmp_path, "w") as f:
        f.writelines(lines)
    os.system("crontab " + tmp_path)
    os.remove(tmp_path)


def _pausedLines(lines):
    '''
    Pure transform: comments out (never deletes) the lines matching
    PAUSABLE_JOB_SUBSTRINGS and leaves every other line untouched. Separate from
    pauseCaptureJobs() so it can be unit tested without a crontab.
    '''
    return [
        "#" + line if (not line.startswith("#") and
                        any(s in line for s in PAUSABLE_JOB_SUBSTRINGS))
        else line
        for line in lines
    ]


def pauseCaptureJobs():
    '''
    Comments out (never deletes) the capture and watchdog cron lines (see
    PAUSABLE_JOB_SUBSTRINGS); other jobs keep running. Returns the original crontab
    lines, to pass to resumeCaptureJobs() in a finally block.
    '''
    original = _currentCrontabLines()
    _installCrontabLines(_pausedLines(original))
    return original


def resumeCaptureJobs(original_lines):
    '''Restores the exact crontab lines a prior pauseCaptureJobs() call returned.'''
    _installCrontabLines(original_lines)


def main():
    s = getTimes()
    return


if __name__ == "__main__":
   main()




