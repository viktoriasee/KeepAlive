"""Tests for the readers of scripts/hw_test.py. They need no phone.

    python -m unittest discover -s scripts/tests

Two kinds: answers that real phones gave, quoted here, and fixtures, which are whole
sets of answers taken with "hw_test.py fixture" (scripts/tests/fixtures/*.json). When
Android changes an answer, take a new fixture on a phone with that version: the test
that fails names the reader to fix.
"""

import importlib.util
import json
import unittest
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("hw_test", HERE.parent / "hw_test.py")
hw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hw)


class AnswersSeenOnPhones(unittest.TestCase):
    """Pixel 6 and Pixel 9, GrapheneOS, Android 17, January 2027."""

    def test_volume(self):
        self.assertEqual(hw.volume_number("volume is 6 in range [1..7]"), 6)
        self.assertEqual(hw.volume_number("[V] volume is 13 in range [0..25]"), 13)
        self.assertIsNone(hw.volume_number("Error: no such stream"))

    def test_steps_per_output(self):
        audio = (
            "- STREAM_MUSIC:\n"
            "   Current: 1 (earpiece): 14, 2 (speaker): 11, 20 (bt_sco): 8, 80 (bt_a2dp): 3, 40000000 (default): 8\n"
            "   Devices: bt_a2dp(80)\n"
            "- STREAM_ALARM:\n"
            "   Current: 2 (speaker): 1, 80 (bt_a2dp): 6, 40000000 (default): 6\n"
            "   Devices: bt_a2dp(80), speaker(2)\n"
        )
        self.assertEqual(hw.parse_stream_levels(audio, "STREAM_ALARM"), "speaker 1, bt_a2dp 6, default 6")
        self.assertEqual(hw.parse_stream_levels(audio, "STREAM_MUSIC"),
                         "earpiece 14, speaker 11, bt_sco 8, bt_a2dp 3, default 8")
        self.assertEqual(hw.parse_alarm_output(audio), "Devices: bt_a2dp(80), speaker(2)")
        self.assertEqual(hw.parse_audio_outputs(audio), "bt_a2dp, speaker")
        self.assertEqual(hw.parse_stream_levels("nothing here", "STREAM_ALARM"), "")

    def test_app_op_with_times_and_uid_mode(self):
        answer = ("Uid mode: USE_FULL_SCREEN_INTENT: allow\n"
                  "USE_FULL_SCREEN_INTENT: allow; time=+8m52s583ms ago; rejectTime=+22m42s117ms ago")
        self.assertTrue(hw.appop_allowed(answer, "USE_FULL_SCREEN_INTENT"))
        self.assertEqual(hw.age_seconds(answer, "time"), 532)
        self.assertEqual(hw.age_seconds(answer, "rejectTime"), 1362)
        self.assertTrue(hw.describe_full_screen(answer).startswith("allowed"))

    def test_app_op_refused_or_unset(self):
        refused = "Uid mode: USE_FULL_SCREEN_INTENT: ignore\nUSE_FULL_SCREEN_INTENT: ignore; rejectTime=+29s715ms ago"
        self.assertFalse(hw.appop_allowed(refused, "USE_FULL_SCREEN_INTENT"))
        self.assertTrue(hw.describe_full_screen(refused).startswith("NOT allowed"))
        unset = "USE_FULL_SCREEN_INTENT: default; rejectTime=+63d17h17m26s361ms ago"
        self.assertFalse(hw.appop_allowed(unset, "USE_FULL_SCREEN_INTENT"))
        self.assertTrue(hw.describe_full_screen(unset).startswith("never set by hand"))
        self.assertFalse(hw.appop_allowed("No operations.", "GET_USAGE_STATS"))
        # the phone's answer to a package name that does not exist
        self.assertFalse(hw.appop_allowed("Error: No UID for package:x in user 0", "GET_USAGE_STATS"))

    def test_adb_version(self):
        self.assertEqual(
            hw.parse_adb_version("Android Debug Bridge version 1.0.41\nVersion 37.0.0-14910828\nInstalled as adb.exe"),
            "1.0.41, platform-tools 37.0.0-14910828")
        self.assertEqual(hw.parse_adb_version("'adb' is not recognized"), "unknown")

    def test_sim(self):
        self.assertEqual(hw.parse_sim_state("ABSENT"), "none")
        self.assertEqual(hw.parse_sim_state("ABSENT,ABSENT"), "none")
        self.assertEqual(hw.parse_sim_state("LOADED,ABSENT"), "ready")
        self.assertEqual(hw.parse_sim_state(""), "unknown")

    def test_network(self):
        self.assertEqual(hw.parse_network("mServiceState={mVoiceRegState=0(IN_SERVICE), mDataRegState=0"), "in service")
        self.assertEqual(hw.parse_network("mVoiceRegState=1(OUT_OF_SERVICE)"), "no service")
        self.assertEqual(hw.parse_network("mVoiceRegState=3(POWER_OFF)"), "radio off")
        self.assertEqual(hw.parse_network("nothing"), "unknown")


    def test_alarm_given_as_a_distance_from_now(self):
        # Pixel 6, Android 17: the periodic check is an alarm on the time since boot
        dump = ("    ELAPSED_WAKEUP #7: Alarm{62e5540 type 2 origWhen 33828038 whenElapsed 33828038 io.keepalive.lite.android.debug}\n"
                "      type=ELAPSED_WAKEUP origWhen=+8m39s760ms window=+7m29s999ms repeatInterval=0 count=0 flags=0x20")
        now = datetime(2027, 1, 2, 12, 0, 0)
        self.assertEqual(hw.parse_pending_alarms(dump, "io.keepalive.lite.android.debug", now),
                         [datetime(2027, 1, 2, 12, 8, 39)])
        overdue = dump.replace("origWhen=+8m39s760ms", "origWhen=-5s12ms")
        self.assertEqual(hw.parse_pending_alarms(overdue, "io.keepalive.lite.android.debug", now),
                         [datetime(2027, 1, 2, 11, 59, 55)])
        dated = ("    RTC_WAKEUP #1: Alarm{a1 type 0 origWhen 1 whenElapsed 2 io.keepalive.android}\n"
                 "      type=RTC_WAKEUP origWhen=2026-12-31 18:40:00.000 window=0")
        self.assertEqual(hw.parse_pending_alarms(dated, "io.keepalive.android", now),
                         [datetime(2026, 12, 31, 18, 40)])


    def test_two_sim_slots(self):
        # Pixel 9 with one SIM: the empty slot reports out of service
        self.assertEqual(hw.parse_network("mVoiceRegState=1(OUT_OF_SERVICE)\nmVoiceRegState=0(IN_SERVICE)"), "in service")
        self.assertEqual(hw.parse_network("mVoiceRegState=1(OUT_OF_SERVICE)\nmVoiceRegState=1(OUT_OF_SERVICE)"), "no service")
        self.assertEqual(hw.parse_call_state("mCallState=0\nmCallState=1"), "ringing")
        self.assertEqual(hw.parse_call_state("mCallState=0\nmCallState=0"), "no call")
        self.assertEqual(hw.parse_sim_state("NOT_READY,LOADED"), "ready")

    def test_history_of_service_states_does_not_count(self):
        # the dump repeats past states after the two slots; an old "in service" must
        # not hide that the phone has none now
        slot = "    mCallState=0\n    mServiceState={mVoiceRegState=1(OUT_OF_SERVICE), mDataRegState=1(OUT_OF_SERVICE)}\n"
        history = "      12:00:01.000 - notifyServiceState: state={mVoiceRegState=0(IN_SERVICE), mDataRegState=0}\n" * 5
        self.assertEqual(hw.parse_network(slot + slot + history), "no service")
        self.assertEqual(hw.current_service_states(slot + slot + history), ["1(OUT_OF_SERVICE)", "1(OUT_OF_SERVICE)"])
        # the shortened form of fixtures and of the recorder: one call state per slot
        short = "mCallState=0\nmCallState=0\nmVoiceRegState=1\nmVoiceRegState=1\n" + "mVoiceRegState=0\n" * 9
        self.assertEqual(hw.parse_network(short), "no service")

    def test_call_screen_behind_the_unlock_prompt(self):
        # Pixel 6, a call during the pre-warning (CAL-02): the unlock prompt has the
        # focus, the call screen of the phone app is open behind it
        dump = ("  mCurrentFocus=Window{d6c89fc u0 DeviceEntryView}\n"
                "  mFocusedApp=ActivityRecord{102959058 u0 org.fossify.phone/.activities.CallActivity t132}\n"
                "    isKeyguardShowing=true")
        self.assertEqual(hw.parse_front_window(dump), "DeviceEntryView")
        self.assertEqual(hw.parse_app_behind(dump), "org.fossify.phone/.activities.CallActivity")
        shown = ("  mCurrentFocus=Window{9e62cbe u0 org.fossify.phone/org.fossify.phone.activities.CallActivity}\n"
                 "  mFocusedApp=ActivityRecord{11356889 u0 org.fossify.phone/.activities.CallActivity t130}")
        self.assertEqual(hw.parse_app_behind(shown), "the same")
        self.assertEqual(hw.parse_app_behind(""), "unknown")

    def test_sim_lock(self):
        # Pixel 6, SIM lock on and the PIN entered: the states as the phone gave them,
        # with the history entries ("pin1=") that must not count
        real = ("mIccLockEnabled=true\nmPin1Replaced=false\nmPin1State=PINSTATE_ENABLED_VERIFIED\n"
                "mPin2State=PINSTATE_ENABLED_NOT_VERIFIED\nmUniversalPinState=PINSTATE_ENABLED_VERIFIED\n"
                "pin1=PINSTATE_ENABLED_NOT_VERIFIED\npin1=PINSTATE_ENABLED_VERIFIED\npin2=PINSTATE_ENABLED_NOT_VERIFIED")
        self.assertEqual(hw.parse_sim_lock(real), "on")
        self.assertEqual(hw.parse_sim_lock("mPin1State=PINSTATE_ENABLED_VERIFIED\nmIccLockEnabled=true"), "on")
        self.assertEqual(hw.parse_sim_lock("mPin1State=PINSTATE_ENABLED_NOT_VERIFIED"), "on, and the PIN has not been entered")
        self.assertEqual(hw.parse_sim_lock("mPin1State=PINSTATE_DISABLED\nmIccLockEnabled=false"), "off")
        self.assertEqual(hw.parse_sim_lock("mPin1State=PINSTATE_UNKNOWN\nmPin1State=PINSTATE_ENABLED_VERIFIED"), "on")
        self.assertEqual(hw.parse_sim_lock("mPin1State=PINSTATE_ENABLED_BLOCKED"), "blocked")
        self.assertEqual(hw.parse_sim_lock(""), "unknown")
        self.assertEqual(hw.parse_sim_state("PIN_REQUIRED"), "locked")
        self.assertEqual(hw.parse_sim_state("ABSENT,PIN_REQUIRED"), "locked")
        self.assertEqual(hw.parse_sim_state("LOADED"), "ready")

    def test_before_and_after_first_unlock(self):
        # the form of Android's UserManagerService dump; not yet seen from a real phone
        dump = ("  UserInfo{0:Owner:c13} serialNo=0 isPrimary=true\n    Type: android.os.usertype.full.SYSTEM\n"
                "    State: RUNNING_LOCKED\n  UserInfo{10:Work:1030} serialNo=10\n    State: -1\n")
        self.assertEqual(hw.parse_user_state(dump), "RUNNING_LOCKED")
        self.assertEqual(hw.parse_first_unlock("RUNNING_LOCKED"), "not yet (before first unlock)")
        self.assertEqual(hw.parse_first_unlock("RUNNING_UNLOCKED"), "done (after first unlock)")
        self.assertEqual(hw.parse_first_unlock("RUNNING_LOCKED", "true"), "not yet (before first unlock)")
        self.assertEqual(hw.parse_first_unlock("", "true"), "done (after first unlock)")
        self.assertEqual(hw.parse_first_unlock("", ""), "unknown")
        self.assertEqual(hw.parse_user_state("nothing here"), "")

    def test_app_op_never_set_with_a_default(self):
        # Pixel 9: the answer for an access nobody ever changed
        self.assertTrue(hw.appop_allowed("No operations.\nDefault mode: allow", "RUN_ANY_IN_BACKGROUND"))
        self.assertFalse(hw.appop_allowed("No operations.", "GET_USAGE_STATS"))

    def test_alarm_list_during_a_pre_warning(self):
        # Pixel 6: two alarms, and a line that names the first of them again
        dump = ("    RTC_WAKEUP #3: Alarm{c1e0031 type 0 origWhen 1798897145900 whenElapsed 33979961 io.keepalive.lite.android.debug}\n"
                "      type=RTC_WAKEUP origWhen=2027-01-02 14:39:05.900 window=0 exactAllowReason=permission repeatInterval=0 count=0 flags=0x3\n"
                "    RTC_WAKEUP #6: Alarm{a79f333 type 0 origWhen 1798897675733 whenElapsed 34509793 io.keepalive.lite.android.debug}\n"
                "      type=RTC_WAKEUP origWhen=2027-01-02 14:47:55.733 window=0 exactAllowReason=permission repeatInterval=0 count=0 flags=0x3\n"
                "  Next wake from idle: Alarm{c1e0031 type 0 origWhen 1798897145900 whenElapsed 33979961 io.keepalive.lite.android.debug}\n"
                "    type=RTC_WAKEUP origWhen=2027-01-02 14:39:05.900 window=0 exactAllowReason=permission repeatInterval=0 count=0 flags=0x3")
        self.assertEqual(hw.parse_pending_alarms(dump, "io.keepalive.lite.android.debug"),
                         [datetime(2027, 1, 2, 14, 39, 5), datetime(2027, 1, 2, 14, 47, 55)])

    def test_the_two_notifications_of_a_pre_warning(self):
        # Pixel 6: Android's own group summary, the alarm service's, and the pre-warning
        dump = ("    NotificationRecord(0x0c05bfdb: pkg=io.keepalive.lite.android.debug user=UserHandle{0} id=0 tag=0|io.keepalive.lite.android.debug|g:Aggregate_AlertingSection importance=4 key=0|x\n"
                "    NotificationRecord(0x0a1fb0d5: pkg=io.keepalive.lite.android.debug user=UserHandle{0} id=9 tag=null importance=4 key=0|io.keepalive.lite.android.debug|9|null|10026: Notification(channel=AlertServiceNotificationChanne\n"
                "    NotificationRecord(0x088babf3: pkg=io.keepalive.lite.android.debug user=UserHandle{0} id=1 tag=null importance=4 key=0|io.keepalive.lite.android.debug|1|null|10026: Notification(channel=AlertNotificationSilentChannel")
        self.assertEqual(hw.parse_prompt_state(dump, "io.keepalive.lite.android.debug"), hw.PROMPT_APP_SOUND)
        player = ("  AudioPlaybackConfiguration piid:151 deviceIds:[4] type:android.media.MediaPlayer u/pid:10026/3095 "
                  "state:started attr:AudioAttributes: usage=USAGE_ALARM content=CONTENT_TYPE_SONIFICATION flags=0x800(FLAG_MUTE_HAPTIC)")
        self.assertEqual(len(hw.parse_alarm_players(player, "10026")), 1)
        self.assertEqual(hw.parse_alarm_players(player, "10027"), [])


class WhatTheReadersMustNeverDo(unittest.TestCase):
    """A reader that cannot read says so. It never makes up a value."""

    def test_empty_answers(self):
        self.assertEqual(hw.parse_ringer_mode(""), "unknown")
        self.assertEqual(hw.parse_dnd_mode(""), "unknown")
        self.assertEqual(hw.parse_alarm_output(""), "unknown")
        self.assertEqual(hw.parse_audio_outputs(""), "not listed")
        self.assertEqual(hw.parse_call_state(""), "unknown")
        self.assertEqual(hw.parse_front_window(""), "unknown")
        self.assertEqual(hw.parse_prompt_state("", "io.keepalive.android"), hw.PROMPT_NONE)
        self.assertEqual(hw.parse_pending_alarms("", "io.keepalive.android"), [])

    def test_an_error_from_adb_is_not_a_reading(self):
        error = "error: no devices/emulators found"
        self.assertEqual(hw.parse_ringer_mode(error), "unknown")
        self.assertEqual(hw.parse_network(error), "unknown")
        self.assertIsNone(hw.volume_number(error))

    def test_statistics_are_not_pending_alarms(self):
        # the alarm dump names the package in its statistics long after monitoring is off
        dump = "  Alarm Stats:\n  u0a234:io.keepalive.android +1s running, 5 wakeups:\n"
        self.assertEqual(hw.parse_pending_alarms(dump, "io.keepalive.android"), [])

    def test_front_window(self):
        self.assertEqual(hw.parse_front_window("  mCurrentFocus=Window{9f u0 NotificationShade}"), "NotificationShade")
        self.assertEqual(
            hw.parse_front_window("  mCurrentFocus=Window{1a u0 org.fossify.phone/org.fossify.phone.activities.CallActivity}"),
            "org.fossify.phone/.activities.CallActivity")
        self.assertEqual(hw.parse_front_window("  mCurrentFocus=null"), "none")


class Fixtures(unittest.TestCase):
    """Every fixture: the readers still make of the phone's answers what was checked on the phone."""

    def test_fixtures(self):
        paths = sorted((HERE / "fixtures").glob("*.json"))
        for path in paths:
            fixture = json.loads(path.read_text(encoding="utf-8"))
            meta = fixture["meta"]
            with self.subTest(fixture=path.name):
                now = hw.readings_from_raw(fixture["raw"], meta["package"], meta["uid"])
                # JSON has no tuples and turns keys to strings: compare through JSON
                self.assertEqual(json.loads(json.dumps(now)), fixture["expected"])


if __name__ == "__main__":
    unittest.main()
