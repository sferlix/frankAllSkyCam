'''
Unit tests for the night hours crontab.py derives from a week of dusk/dawn times, for its
weekly self-run line, the kept generateExtraData interval and the paused-session guard.
'''

import datetime

from frankAllSkyCam import crontab


def _schedules(lines):
    return [line.split(" python3")[0] for line in lines]


def _night(dusk, dawn):
    return ("night", dusk, dawn)


def test_night_starts_the_hour_before_the_earliest_dusk_and_ends_after_the_latest_dawn():
    # dusk 17:53..17:58, dawn 06:41..06:48
    days = [_night(17 * 60 + 53 + k, 6 * 60 + 41 + k) for k in range(8)]
    assert crontab._nightHours(days) == (7, 17)


def test_whole_hours_are_kept():
    assert crontab._nightHours([_night(18 * 60, 7 * 60)]) == (7, 18)


def test_no_overlap_on_any_day_of_the_window():
    # dusk moving earlier by 2 min a day, dawn later by 1 min a day
    days = [_night(19 * 60 + 10 - 2 * k, 5 * 60 + 50 + k) for k in range(8)]
    mat, ser = crontab._nightHours(days)
    assert all(ser * 60 <= d[1] and mat * 60 >= d[2] for d in days)


def test_dusk_after_midnight_counts_as_late_evening():
    assert crontab._nightHours([_night(0 * 60 + 20, 2 * 60 + 10)]) == (3, 24)
    assert _schedules(crontab._captureLines(3, 24, 2, "log")) == ["*/1 3-23 * * *", "*/2 0-2 * * * "]


def test_days_without_night_are_ignored_and_a_week_without_any_runs_every_minute():
    assert crontab._nightHours([("none",), _night(22 * 60 + 40, 4 * 60 + 10)]) == (5, 22)
    assert crontab._nightHours([("none",)] * 8) == (0, 24)
    assert _schedules(crontab._captureLines(0, 24, 2, "log")) == ["*/1 0-23 * * *"]


def test_a_day_that_is_all_night_makes_the_whole_day_night():
    assert crontab._nightHours([("all",), _night(16 * 60, 8 * 60)]) == (0, 0)
    assert _schedules(crontab._captureLines(0, 0, 2, "log")) == ["*/2 0-23 * * *"]


def test_week_of_real_dusk_and_dawn_times():
    days = crontab._duskDawnDays("44.73", "9.30", datetime.date(2026, 12, 7), 8)
    assert len(days) == 8
    assert all(d[0] == "night" and 0 <= d[1] < 1440 and 0 <= d[2] < 1440 for d in days)


def test_no_night_near_the_pole_in_summer_does_not_raise():
    days = crontab._duskDawnDays("70.0", "20.0", datetime.date(2027, 6, 18), 3)
    assert [d[0] for d in days] == ["none"] * 3


def test_runs_itself_weekly():
    assert crontab.SELF_SCHEDULE.split()[2:] == ["*", "*", "1"]


def test_keeps_the_generate_extra_data_interval_of_the_existing_line():
    path = "/home/pi/frankAllSkyCam/tools/generateExtraData.py"
    lines = ["#*/2 * * * * python3 " + path + " >x 2>&1\n",
             "*/3 * * * * python3 " + path + " >/home/pi/frankAllSkyCam/log/g.log 2>&1\n"]
    assert crontab._existingSchedule(lines, path) == "*/3 * * * *"
    assert crontab._existingSchedule(lines[:1], path) is None


def test_capture_paused_for_a_dark_session_is_detected():
    paused = ["#*/2 18-23 * * * python3 -m frankAllSkyCam >log/capture.log 2>&1\n"]
    running = ["*/2 18-23 * * * python3 -m frankAllSkyCam >log/capture.log 2>&1\n",
               "#PAUSED# */15 * * * * python3 -m frankAllSkyCam.watchDog >log/watchdog.log 2>&1\n"]
    assert crontab._capturePaused(paused)
    assert not crontab._capturePaused(running)
