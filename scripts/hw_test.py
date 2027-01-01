#!/usr/bin/env python3
"""Helper for the hardware cases in docs/release-checklist.md.

It puts a phone into the state a case needs (ringer mode, alarm volume, Do Not
Disturb), pokes the alarm the way a user would (volume key, notification shade, a
notification from another app) and records what Android reports while the "Are you
there?" prompt is up. It does not listen: whether the speaker and the headset play
is for the tester to hear and to write down.

It cannot start a prompt. The app's receivers are not exported, so the prompt has
to come from a real check period (see "Common setup" in the checklist).

Needs a current Python 3 and adb on the PATH, nothing else. (Developed with Python 3.13;
it uses nothing newer than 3.9.) Runs on Windows, Linux
and macOS. No root. Release builds strip their logcat output, so everything here
reads dumpsys; the logcat excerpt is only useful on debug builds.

    python scripts/hw_test.py [-s SERIAL] [-p PACKAGE] [-o DIR] COMMAND [ARGS]
"""

import argparse
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

PROMPT_NOTIFICATION_ID = 1
SOUNDLESS_CHANNEL = "AlertNotificationSilentChannel"
ALARM_SERVICE = "AreYouThereAlarmService"
KNOWN_PACKAGES = (
    "io.keepalive.android",
    "io.keepalive.lite.android",
    "io.keepalive.android.debug",
    "io.keepalive.lite.android.debug",
)
LOGCAT_TAGS = re.compile(
    r"AreYouThere|AlarmSound|AlarmReceiver|DoAlertCheck|AlertService|BootBroadcastReceiver|SmsAlertSender"
)
STREAM_ALARM = "4"
STREAM_MUSIC = "3"

PROMPT_NONE = "none"
PROMPT_APP_SOUND = "posted, the app owns the sound (alarm)"
PROMPT_FALLBACK = "posted, the notification makes the sound (fallback)"


class Failure(Exception):
    """Something the tester has to fix. Printed without a traceback."""


# ---- reading dumpsys output: plain functions of text, so they can be tested ---------


def parse_ringer_mode(dumpsys_audio):
    # "- mode (internal) = SILENT" under the "Ringer mode:" heading
    match = re.search(r"mode \(internal\)\s*=\s*(\S+)", dumpsys_audio)
    return match.group(1) if match else "unknown"


def parse_dnd_mode(zen_mode):
    return {
        "0": "off",
        "1": "priority only",
        "2": "total silence",
        "3": "alarms only",
    }.get(zen_mode.strip(), "unknown")


def parse_alarm_output(dumpsys_audio):
    # the "Devices:" line of the alarm stream names where an alarm would go
    in_alarm_stream = False
    for line in dumpsys_audio.splitlines():
        if "- STREAM_ALARM:" in line:
            in_alarm_stream = True
        elif in_alarm_stream and "Devices:" in line:
            return line.strip()
        elif in_alarm_stream and line.lstrip().startswith("- STREAM_"):
            break
    return "unknown"


def parse_stream_levels(dumpsys_audio, stream_name):
    """The volume steps Android keeps for one stream, per output device.

    The audio dump has, under "- STREAM_ALARM:", a line such as
    "Current: 2 (speaker): 7, 80 (bt_a2dp): 5, 40000000 (default): 4". Returned as
    "speaker 7, bt_a2dp 5, default 4", or "" when the dump has no such line.
    """
    inside = False
    for line in dumpsys_audio.splitlines():
        if line.strip().startswith("- STREAM_"):
            inside = line.strip() == "- %s:" % stream_name
        elif inside and "Current:" in line:
            pairs = re.findall(r"\(([^)]+)\):\s*(\d+)", line)
            return ", ".join("%s %s" % pair for pair in pairs)
    return ""


def parse_lock_state(dumpsys_window):
    locked = re.search(
        r"mDreamingLockscreen=true|isKeyguardShowing=true|mShowingLockscreen=true|KeyguardShowing=true",
        dumpsys_window,
    )
    return "locked" if locked else "unlocked"


def parse_call_state(telephony_registry):
    match = re.search(r"mCallState=(\d)", telephony_registry)
    states = {"0": "no call", "1": "ringing", "2": "in a call"}
    return states.get(match.group(1), "unknown") if match else "unknown"


def parse_prompt_state(dumpsys_notification, package):
    record = re.compile(
        r"NotificationRecord.*pkg=%s .*id=%d " % (re.escape(package), PROMPT_NOTIFICATION_ID)
    )
    for line in dumpsys_notification.splitlines():
        if record.search(line):
            return PROMPT_APP_SOUND if SOUNDLESS_CHANNEL in line else PROMPT_FALLBACK
    return PROMPT_NONE


def parse_permission(dumpsys_package, permission):
    match = re.search(r"android\.permission\.%s: granted=(true|false)" % permission, dumpsys_package)
    if not match:
        # a permission the app was never asked to use has no line of its own
        return "NOT granted (never requested)"
    return "granted" if match.group(1) == "true" else "NOT granted"


def parse_appop(appops_get):
    lines = appops_get.strip().splitlines()
    first = lines[0].strip() if lines else ""
    if not first:
        return "unknown"
    if first.startswith("No operations"):
        # nothing was ever set for the app: Android applies its default, which
        #  differs per access and per way of installing
        return "never set (Android's default applies: check on the phone)"
    return first


def appop_allowed(appops_get, op):
    """Whether the answer of 'appops get' says the access is allowed.

    The answer can be "OP: allow", "OP: allow; time=+3m ago; rejectTime=..." or two
    lines, "Uid mode: OP: allow" and the app's own. Allowed when a line allows it and
    none refuses it.
    """
    modes = re.findall(r"%s: (\w+)" % re.escape(op), appops_get)
    return "allow" in modes and not any(mode in ("ignore", "deny", "errored") for mode in modes)


def describe_full_screen(appops_get):
    """The phone app's full-screen notifications in words, from 'appops get'."""
    modes = re.findall(r"USE_FULL_SCREEN_INTENT: (\w+)", appops_get)
    refused = re.search(r"rejectTime=\+(\w+?)\d*ms ago", appops_get)
    if not modes:
        text = "never set by hand (Android decides)"
    elif any(mode in ("ignore", "deny", "errored") for mode in modes):
        text = "NOT allowed"
    elif "allow" in modes:
        text = "allowed"
    else:
        text = "never set by hand (Android decides)"
    if refused:
        text += "; Android last refused one %s ago" % refused.group(1)
    return text


def parse_alarm_service(dumpsys_services):
    running = re.search(r"ServiceRecord.*%s" % ALARM_SERVICE, dumpsys_services)
    return "running" if running else "not running"


def parse_alarm_players(dumpsys_audio, uid):
    """The app's alarm players as Android lists them, one line each."""
    owner = re.compile(r"u/pid: ?%s/" % re.escape(uid))
    return [
        line.strip()
        for line in dumpsys_audio.splitlines()
        if owner.search(line) and "USAGE_ALARM" in line
    ]


def summarise(samples):
    """samples: (time, prompt, service, started players, player ids) per second."""
    counts = [started for _, _, _, started, _ in samples]
    ids = set()
    for sample in samples:
        ids.update(sample[4])
    return [
        "samples: %d" % len(samples),
        "prompt posted: %d" % sum(1 for s in samples if s[1] != PROMPT_NONE),
        "app owned the sound: %d" % sum(1 for s in samples if s[1] == PROMPT_APP_SOUND),
        "alarm service running: %d" % sum(1 for s in samples if s[2] == "running"),
        "alarm players started: min %d, max %d" % (min(counts, default=0), max(counts, default=0)),
        "distinct alarm players seen: %d" % len(ids),
    ]


HOW_TO_READ = """
How to read it: one continuous alarm shows a steady player count and a set of
player ids that does not grow. Ids that keep appearing mean the player was
restarted (the SND-04 symptom). Zero players with the prompt posted means the
notification makes the sound (fallback, SND-06). Treat this as a hint: the
verdict is what you heard.
"""


# ---- the phone -----------------------------------------------------------------------


class Phone:
    def __init__(self, serial, package):
        if not shutil.which("adb"):
            raise Failure("adb is not installed or not on the PATH")
        self.serial = serial
        state = self.adb("get-state").strip()
        if state != "device":
            raise Failure(
                "no phone answers on adb (%s). On GrapheneOS set the USB-C port to On, see SYS-04."
                % (state or "no answer")
            )
        self.package = self.check_package(package) if package else self.find_package()

    def adb(self, *args):
        command = ["adb"]
        if self.serial:
            command += ["-s", self.serial]
        result = subprocess.run(
            command + list(args),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            encoding="utf-8",
            errors="replace",
        )
        return result.stdout.replace("\r", "")

    def shell(self, *args):
        return self.adb("shell", *args)

    def check_package(self, package):
        """The package given with -p, as the phone knows it."""
        # "pm list packages" prints "package:name", which is easily copied whole
        package = package.strip()
        if package.startswith("package:"):
            package = package[len("package:"):]
        installed = [
            line[len("package:"):].strip()
            for line in self.shell("pm", "list", "packages").splitlines()
            if line.startswith("package:")
        ]
        if package not in installed:
            near = [name for name in installed if "keepalive" in name]
            raise Failure(
                "no app named '%s' is installed on the phone.%s"
                % (package, " Installed KeepAlive builds: %s." % ", ".join(near) if near else "")
            )
        return package

    def find_package(self):
        installed = set(self.shell("pm", "list", "packages").split())
        found = [p for p in KNOWN_PACKAGES if "package:" + p in installed]
        if not found:
            raise Failure("no KeepAlive build is installed")
        if len(found) > 1:
            raise Failure(
                "more than one KeepAlive build is installed (%s), choose one with -p" % ", ".join(found)
            )
        return found[0]

    def uid(self):
        listing = self.shell("cmd", "package", "list", "packages", "-U", self.package)
        match = re.search(r"package:%s uid:(\d+)" % re.escape(self.package), listing)
        if not match:
            raise Failure("could not find the app's uid")
        return match.group(1)

    def prop(self, name):
        return self.shell("getprop", name).strip()

    def first_line(self, *args):
        lines = self.shell(*args).strip().splitlines()
        return lines[0].strip() if lines else ""

    def dumpsys_audio(self):
        return self.shell("dumpsys", "audio")

    def dumpsys_notification(self):
        return self.shell("dumpsys", "notification", "--noredact")

    def dumpsys_services(self):
        return self.shell("dumpsys", "activity", "services", self.package)

    def alarm_volume(self):
        out = self.shell("cmd", "media_session", "volume", "--stream", STREAM_ALARM, "--get")
        for line in out.splitlines():
            if "volume is" in line.lower():
                # "[V] volume is 6 in range [1..7]" on some versions
                return line[line.lower().index("volume is"):].strip()
        return "unknown"

    def prompt_state(self):
        return parse_prompt_state(self.dumpsys_notification(), self.package)

    def alarm_service(self):
        return parse_alarm_service(self.dumpsys_services())

    def lock_state(self):
        return parse_lock_state(self.shell("dumpsys", "window"))

    def stream_volume(self, stream):
        out = self.shell("cmd", "media_session", "volume", "--stream", stream, "--get")
        for line in out.splitlines():
            if "volume is" in line.lower():
                return line[line.lower().index("volume is"):].strip()
        return "unknown"

    def appop(self, package, op):
        return parse_appop(self.shell("cmd", "appops", "get", package, op))

    def default_dialer(self):
        """The package of the default phone app, or "" when the phone does not say.

        Asked in three ways, because the answer differs between Android versions and
        can be missing while the phone is locked. Remembered once found.
        """
        if getattr(self, "_dialer", ""):
            return self._dialer
        self.dialer_answers = []
        for command in (
            ("cmd", "telecom", "get-default-dialer"),
            ("cmd", "role", "get-role-holders", "android.app.role.DIALER"),
            ("settings", "get", "secure", "dialer_default_application"),
        ):
            answer = self.shell(*command).strip()
            self.dialer_answers.append("%s -> %s" % (" ".join(command), answer or "(nothing)"))
            # a package name: at least two parts joined by dots, nothing else on the line
            for line in answer.splitlines():
                if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+", line.strip()):
                    self._dialer = line.strip()
                    return self._dialer
        return ""

    def phone_app_lines(self):
        """The default phone app and the two settings that decide how it shows a call."""
        dialer = self.default_dialer()
        if not dialer:
            return ["phone app:      the script could not find out which app it is. The phone said:"] + [
                "    " + answer for answer in self.dialer_answers
            ]
        dump = self.shell("dumpsys", "package", dialer)
        version = re.search(r"versionName=(\S+)", dump)
        return [
            "phone app:      %s, version %s" % (dialer, version.group(1) if version else "unknown"),
            "  its full-screen notifications: %s"
            % describe_full_screen(self.shell("cmd", "appops", "get", dialer, "USE_FULL_SCREEN_INTENT")),
            "  its notifications:             %s" % parse_permission(dump, "POST_NOTIFICATIONS"),
            "  its display over other apps:   %s" % (
                "allowed" if appop_allowed(
                    self.shell("cmd", "appops", "get", dialer, "SYSTEM_ALERT_WINDOW"), "SYSTEM_ALERT_WINDOW")
                else "not allowed, or never set"),
        ]

    def state_lines(self):
        audio = self.dumpsys_audio()
        version = re.search(r"versionName=\S+", self.shell("dumpsys", "package", self.package))
        return [
            "phone:          %s, Android %s (API %s), %s"
            % (
                self.prop("ro.product.model"),
                self.prop("ro.build.version.release"),
                self.prop("ro.build.version.sdk"),
                self.prop("ro.build.display.id"),
            ),
            "app:            %s %s" % (self.package, version.group(0) if version else ""),
            "ringer:         %s" % parse_ringer_mode(audio),
            "do not disturb: %s" % parse_dnd_mode(self.shell("settings", "get", "global", "zen_mode")),
            "alarm volume:   %s" % self.alarm_volume(),
            "alarm output:   %s" % parse_alarm_output(audio),
            "  steps per output, alarm stream: %s" % (parse_stream_levels(audio, "STREAM_ALARM") or "not listed"),
            "  steps per output, media stream: %s" % (parse_stream_levels(audio, "STREAM_MUSIC") or "not listed"),
            "screen:         %s" % self.lock_state(),
            "call:           %s" % parse_call_state(self.shell("dumpsys", "telephony.registry")),
            "SIM:            %s" % {
                "ready": "ready",
                "none": "NONE: no alert SMS can be sent and the phone cannot be called (SYS-07)",
                "unknown": "unknown (%s)" % self.prop("gsm.sim.state"),
            }[parse_sim_state(self.prop("gsm.sim.state"))],
            "prompt:         %s" % self.prompt_state(),
            "alarm service:  %s" % self.alarm_service(),
        ] + self.phone_app_lines()


# ---- what the cases need -------------------------------------------------------------

# (label, kind, name, how to do it by hand)
REQUIRED = (
    ("SMS", "permission", "SEND_SMS", "In KeepAlive add an SMS contact and allow SMS when asked."),
    ("notifications", "permission", "POST_NOTIFICATIONS",
     "In KeepAlive tap 'Grant permissions' and allow notifications."),
    ("usage access", "appop", "GET_USAGE_STATS",
     "In KeepAlive tap 'Grant permissions' and turn on usage access for KeepAlive."),
    ("alarms & reminders", "appop", "SCHEDULE_EXACT_ALARM",
     "Phone settings > Apps > Special app access > Alarms & reminders: allow KeepAlive."),
    ("display over other apps", "appop", "SYSTEM_ALERT_WINDOW",
     "Phone settings > Apps > Special app access > Display over other apps: allow KeepAlive."),
)


def missing_requirements(phone):
    """The entries of REQUIRED that the phone does not report as granted."""
    package_dump = phone.shell("dumpsys", "package", phone.package)
    missing = []
    for entry in REQUIRED:
        _, kind, name, _ = entry
        if kind == "permission":
            granted = parse_permission(package_dump, name) == "granted"
        else:
            granted = appop_allowed(phone.shell("cmd", "appops", "get", phone.package, name), name)
        if not granted:
            missing.append(entry)
    return missing


def battery_setting(phone):
    """The app's battery setting as the user sees it: 'restricted', 'optimised' or 'unrestricted'.

    KeepAlive is meant to run with Android's default, "optimised". It warns when the
    setting is "restricted", which blocks background activity. "Unrestricted" exempts
    the app from Doze: a test run like that is kinder to the app than a user's phone.
    """
    background = phone.shell("cmd", "appops", "get", phone.package, "RUN_ANY_IN_BACKGROUND")
    if re.search(r"RUN_ANY_IN_BACKGROUND: (ignore|deny)", background):
        return "restricted"
    if phone.package in phone.shell("dumpsys", "deviceidle", "whitelist"):
        return "unrestricted"
    return "optimised"


BATTERY_NOTES = {
    "optimised": "optimised (Android's default, as the app expects)",
    "unrestricted": "UNRESTRICTED: the app is exempt from battery optimisation, unlike a user's phone.\n"
                    "                           Run 'battery default' to put it back",
    "restricted": "RESTRICTED: background activity is blocked, checks are delayed or dropped.\n"
                  "                           Run 'battery default' to put it back",
}


def cmd_battery(phone, args):
    """Put the app's battery setting back to Android's default."""
    phone.shell("dumpsys", "deviceidle", "whitelist", "-" + phone.package)
    phone.shell("cmd", "appops", "set", phone.package, "RUN_ANY_IN_BACKGROUND", "allow")
    print("battery setting: %s" % BATTERY_NOTES[battery_setting(phone)])


def parse_pending_alarms(dumpsys_alarm, package):
    """The times of the alarms the app has waiting, as (datetime or None) per alarm.

    Only entries of the form "Alarm{... package}" count: the same dump also names the
    package in its statistics, long after monitoring was switched off.
    """
    lines = dumpsys_alarm.splitlines()
    alarms = []
    for index, line in enumerate(lines):
        if "Alarm{" not in line or package not in line:
            continue
        when = None
        for follow in lines[index:index + 6]:
            match = re.search(r"origWhen[= ](\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", follow)
            if match:
                when = datetime.strptime(match.group(1), "%Y-%m-%d %H:%M:%S")
                break
        alarms.append(when)
    return alarms


def pending_alarms(phone):
    return parse_pending_alarms(phone.shell("dumpsys", "alarm"), phone.package)


def monitoring_seems_on(phone):
    # a waiting alarm of the app means a check is scheduled
    return bool(pending_alarms(phone))


def next_check(phone):
    """When the app's next alarm is due, or None when the phone does not say."""
    times = [when for when in pending_alarms(phone) if when]
    return min(times) if times else None


def require_monitoring(phone):
    """Before waiting for a pre-warning: make sure one can come at all."""
    if not monitoring_seems_on(phone):
        print("YOU: Monitoring seems to be OFF in KeepAlive: the app has no check scheduled, so no")
        print("       pre-warning can come. (The app switches monitoring off by itself after an")
        print("       alert has gone out.) Open KeepAlive and switch monitoring on.")
        input("       Press Enter when it is on. ")
        if not monitoring_seems_on(phone):
            # the script may misread this phone, so the tester can overrule it, in words
            print("       The script still sees no scheduled check, so it does not start the test.")
            print("       If KeepAlive's main screen clearly shows monitoring as on, the script is")
            print("       misreading this phone: type 'on' to go ahead, and report it.")
            if input("       Type 'on', or press Enter to stop: ").strip().lower() != "on":
                raise Failure("monitoring is off in KeepAlive. Switch it on and start the case again.")
    due = next_check(phone)
    if due:
        minutes = (due - datetime.now()).total_seconds() / 60
        print("        The app's next check is due at %s." % due.strftime("%H:%M"))
        if minutes > 20:
            raise Failure(
                "the next check is %d minutes away. The check period in KeepAlive is not 0.17 hours:\n"
                "       set it (and the waiting time to 10 minutes), then start the case again." % minutes
            )


def parse_sim_state(gsm_sim_state):
    """'ready', 'none' or 'unknown' from the property gsm.sim.state (one entry per slot)."""
    states = [s.strip().upper() for s in gsm_sim_state.split(",") if s.strip()]
    if any(s in ("LOADED", "READY") for s in states):
        return "ready"
    if states and all(s in ("ABSENT", "NOT_READY", "UNKNOWN", "CARD_IO_ERROR") for s in states):
        return "none"
    return "unknown"


def sim_state(phone):
    return parse_sim_state(phone.prop("gsm.sim.state"))


def volume_number(stream_volume):
    """The number in "volume is 6 in range [1..7]", or None."""
    match = re.search(r"volume is (\d+)", stream_volume)
    return int(match.group(1)) if match else None


def headset_connected(phone):
    output = parse_alarm_output(phone.dumpsys_audio()).lower()
    return any(word in output for word in ("bt_", "ble_", "headset", "headphone", "hearing", "usb_"))


# ---- commands ------------------------------------------------------------------------


def cmd_state(phone, args):
    print("\n".join(phone.state_lines()))


def cmd_doctor(phone, args):
    cmd_state(phone, args)
    missing = missing_requirements(phone)
    missing_names = [entry[2] for entry in missing]
    battery = battery_setting(phone)
    print("\nneeded for every case except SETUP:")
    for label, _, name, _ in REQUIRED:
        print("  %-24s %s" % (label + ":", "MISSING" if name in missing_names else "ok"))
    print("  %-24s %s" % ("monitoring on:", "ok" if monitoring_seems_on(phone) else "seems OFF"))
    print("  %-24s %s" % ("battery setting:", BATTERY_NOTES[battery]))
    print("\nmust be off unless a case turns it on:")
    print("  %-24s %s" % ("do not disturb:", parse_dnd_mode(phone.shell("settings", "get", "global", "zen_mode"))))
    print("  %-24s %s" % ("headset:", "connected" if headset_connected(phone) else "none"))
    print("  %-24s %s" % ("call:", parse_call_state(phone.shell("dumpsys", "telephony.registry"))))

    print("\nwhat to do:")
    if missing:
        print("  Run 'prepare': the script grants what is missing.")
        print("  (For the SETUP case leave everything as it is: it tests the app's own requests.)")
    elif battery != "optimised":
        print("  Run 'battery default', so that the app runs under the battery setting a user has.")
    elif not monitoring_seems_on(phone):
        print("  In KeepAlive: add a test SMS contact, set the check period to 0.17 hours and the")
        print("  waiting time to 10 minutes, and switch monitoring on. The script cannot do this.")
    else:
        print("  Nothing. The phone is ready: run 'cases' to see the guided tests.")
    print("\nA line this script could not read shows empty or 'unknown': check it on the phone.")


def cmd_prepare(phone, args):
    """Grant everything the cases need, so that a fresh install can be tested at once."""
    print("Granting what the test cases need. This skips the app's own requests, which the")
    print("SETUP case tests: run SETUP first if you want to test them on this install.\n")
    # an app installed from a file may not get SMS or usage access without this
    phone.shell("cmd", "appops", "set", phone.package, "ACCESS_RESTRICTED_SETTINGS", "allow")
    for _, kind, name, _ in REQUIRED:
        if kind == "permission":
            phone.shell("pm", "grant", phone.package, "android.permission." + name)
        else:
            phone.shell("cmd", "appops", "set", phone.package, name, "allow")
    phone.shell("cmd", "notification", "set_dnd", "off")
    # the battery setting is left at Android's default on purpose, and put back to it if
    #  an earlier version of this script exempted the app: see battery_setting()
    if battery_setting(phone) != "optimised":
        cmd_battery(phone, args)

    missing = missing_requirements(phone)
    for label, _, name, _ in REQUIRED:
        print("  %-24s %s" % (label + ":", "STILL MISSING" if name in [m[2] for m in missing] else "ok"))
    print("  %-24s %s" % ("battery setting:", BATTERY_NOTES[battery_setting(phone)]))

    for _, kind, name, _ in missing:
        if kind == "appop":
            print("\n  the phone says about %s:" % name)
            for line in phone.shell("cmd", "appops", "get", phone.package, name).strip().splitlines():
                print("    " + line.strip())
    if missing:
        print("\nThe phone refused some of it. Do these by hand:")
        for _, _, _, remedy in missing:
            print("  - %s" % remedy)
        print("  If a switch does not react, tap it once and close the 'Restricted setting' notice.")
        print("  Only then does KeepAlive's app info show three dots at the top right, with")
        print("  'Allow restricted settings'. Note what you saw for SET-04.")
    print("\nLeft for you, in KeepAlive (the script cannot change the app's own settings):")
    print("  1. Add a test SMS contact (your second phone), not a real emergency contact.")
    print("  2. Set the check period to 0.17 hours and the waiting time to 10 minutes.")
    print("  3. Switch monitoring on. The main screen must no longer say that monitoring is")
    print("     not possible.")
    print("Then run 'doctor'.")


# cases that do not wait for KeepAlive's pre-warning, so they need none of what it needs
NO_PREWARNING = ("SETUP", "SND-VOLUMES-CLOCK")


def precheck(phone, case_id):
    """Stop a guided run early when the phone is not in a state the case can use."""
    if case_id in NO_PREWARNING:
        return
    missing = missing_requirements(phone)
    if missing:
        raise Failure(
            "the app lacks: %s.\n       Run 'prepare' first; the script grants them."
            % ", ".join(entry[0] for entry in missing)
        )
    if sim_state(phone) == "none":
        if case_id.startswith("CAL") or case_id in ("CON-02", "SYS-02", "SYS-02-NOSERVICE", "SYS-01-ALERT"):
            raise Failure(
                "this phone has no usable SIM. It cannot be called and cannot send the alert SMS,\n"
                "       so this case cannot run here. The sound cases can."
            )
        print("note: this phone has no usable SIM. Nothing is sent if the waiting time runs out.\n")
    require_monitoring(phone)
    phone.shell("cmd", "notification", "set_dnd", "off")


# the ways to set a stream volume over adb. which of them a phone accepts depends on
#  its Android version, and a refused one fails quietly, so each is checked by reading
#  the volume back
#  Seen so far: on a Pixel 6 with Android 17 (GrapheneOS) "cmd audio set-volume" works and
#  "cmd media_session ... --set" has no effect
VOLUME_COMMANDS = (
    ("cmd audio set-volume", lambda s, v: ("cmd", "audio", "set-volume", s, v)),
    ("cmd media_session", lambda s, v: ("cmd", "media_session", "volume", "--stream", s, "--set", v)),
    ("media volume", lambda s, v: ("media", "volume", "--stream", s, "--set", v)),
)
DND_ZEN = {"off": "0", "priority": "1", "none": "2", "alarms": "3"}


def set_volume(phone, stream, value):
    """Set a stream volume and check it. Returns (worked, what the phone said per try)."""
    target = int(value)
    tried = []
    names = [name for name, _ in VOLUME_COMMANDS]
    # the way that worked last time goes first
    preferred = getattr(phone, "volume_command", None)
    if preferred in names:
        names.remove(preferred)
        names.insert(0, preferred)
    for name in names:
        command = dict(VOLUME_COMMANDS)[name](stream, str(target))
        said = " ".join(phone.shell(*command).split())[:160]
        if volume_number(phone.stream_volume(stream)) == target:
            phone.volume_command = name
            return True, tried + ["%s: worked" % name]
        tried.append("%s: no effect%s" % (name, ", the phone said: %s" % said if said else ""))
    # the volume keys, as a tester would press them. they move whichever volume the
    #  phone treats as current, so one press is tried first and checked
    before = volume_number(phone.stream_volume(stream))
    if before is not None and before != target:
        key = "KEYCODE_VOLUME_UP" if target > before else "KEYCODE_VOLUME_DOWN"
        phone.shell("input", "keyevent", key)
        moved = volume_number(phone.stream_volume(stream))
        if moved is not None and moved != before:
            for _ in range(40):
                now = volume_number(phone.stream_volume(stream))
                if now == target or now is None:
                    break
                phone.shell("input", "keyevent",
                            "KEYCODE_VOLUME_UP" if target > now else "KEYCODE_VOLUME_DOWN")
            if volume_number(phone.stream_volume(stream)) == target:
                return True, tried + ["volume keys: worked"]
            tried.append("volume keys: moved it, but not to %d" % target)
        else:
            tried.append("volume keys: they do not move this volume")
    return False, tried


def apply_setting(phone, what, value):
    """Change one setting on the phone and check it. Returns (worked, notes)."""
    if what in ("alarm-volume", "media-volume"):
        if not str(value).isdigit():
            raise Failure("%s needs a number" % what)
        return set_volume(phone, STREAM_ALARM if what == "alarm-volume" else STREAM_MUSIC, value)
    if what == "ringer":
        said = " ".join(phone.shell("cmd", "audio", "set-ringer-mode", value.upper()).split())[:160]
        now = parse_ringer_mode(phone.dumpsys_audio())
        return now == value.upper(), ["the phone reports '%s'%s" % (now, ", and said: %s" % said if said else "")]
    if what == "dnd":
        said = " ".join(phone.shell("cmd", "notification", "set_dnd", value).split())[:160]
        now = phone.shell("settings", "get", "global", "zen_mode").strip()
        return now == DND_ZEN[value], ["the phone reports '%s'%s" % (parse_dnd_mode(now), ", and said: %s" % said if said else "")]
    if what == "airplane":
        phone.shell("cmd", "connectivity", "airplane-mode", "enable" if value == "on" else "disable")
        now = phone.shell("settings", "get", "global", "airplane_mode_on").strip()
        return now == ("1" if value == "on" else "0"), ["the phone reports airplane mode %s" % ("on" if now == "1" else "off")]
    raise Failure("set what? ringer, dnd, alarm-volume, media-volume or airplane")


def cmd_set(phone, args):
    what, value = args.what, args.value
    choices = {
        "ringer": ("normal", "vibrate", "silent"),
        "dnd": ("off", "priority", "alarms", "none"),
        "airplane": ("on", "off"),
    }
    if what in choices and value not in choices[what]:
        raise Failure("%s is one of: %s" % (what, ", ".join(choices[what])))
    worked, notes = apply_setting(phone, what, value)
    if worked:
        print("        %s is now %s." % (what, value))
    else:
        print("        The phone did NOT take %s %s:" % (what, value))
        for note in notes:
            print("          " + note)
    return worked, notes


def cmd_selftest(phone, args):
    """Try every control the script uses, put things back, and say which ones work here."""
    print("Trying what the script can change on this phone. Each change is put back.\n")
    results = []

    def volume_test(what, stream):
        text = phone.stream_volume(stream)
        start = volume_number(text)
        limits = re.search(r"\[(\d+)\.\.(\d+)\]", text)
        if start is None or not limits:
            return results.append((what, False, ["cannot read it: '%s'" % text]))
        low, high = int(limits.group(1)), int(limits.group(2))
        other = high if start != high else low
        worked, notes = set_volume(phone, stream, other)
        set_volume(phone, stream, start)
        results.append((what, worked, notes))

    volume_test("alarm-volume", STREAM_ALARM)
    volume_test("media-volume", STREAM_MUSIC)

    ringer = parse_ringer_mode(phone.dumpsys_audio()).lower()
    other = "silent" if ringer != "silent" else "normal"
    worked, notes = apply_setting(phone, "ringer", other)
    if ringer in ("normal", "vibrate", "silent"):
        apply_setting(phone, "ringer", ringer)
    results.append(("ringer", worked, notes))

    zen = phone.shell("settings", "get", "global", "zen_mode").strip()
    worked, notes = apply_setting(phone, "dnd", "priority" if zen != "1" else "off")
    back = [name for name, number in DND_ZEN.items() if number == zen]
    apply_setting(phone, "dnd", back[0] if back else "off")
    results.append(("dnd", worked, notes))

    results.append(("read: default phone app", bool(phone.default_dialer()),
                    getattr(phone, "dialer_answers", [])))
    results.append(("read: SIM", sim_state(phone) != "unknown", ["gsm.sim.state = '%s'" % phone.prop("gsm.sim.state")]))
    results.append(("read: alarm output", parse_alarm_output(phone.dumpsys_audio()) != "unknown", []))

    for what, worked, notes in results:
        how = [note[:-len(": worked")] for note in notes if note.endswith(": worked")]
        print("  %-26s %s" % (what + ":", ("works" + (" (%s)" % how[0] if how else "")) if worked
                                else "DOES NOT WORK"))
        if not worked:
            for note in notes:
                print("      " + note)
    failed = [what for what, worked, _ in results if not worked]
    print()
    if failed:
        print("Not working here: %s. Cases that need them stop at their first step and say so." % ", ".join(failed))
        print("Send these lines to whoever maintains the script.")
    else:
        print("Everything the script needs to change or read works on this phone.")
    print("Not tried: airplane mode (it would cut a Wi-Fi debugging link) and the volume, shade")
    print("and notification pokes, whose effect the script cannot read back.")


def cmd_lock(phone, args):
    phone.shell("input", "keyevent", "KEYCODE_SLEEP")
    time.sleep(2)
    print("screen: %s" % phone.lock_state())


def clock():
    return datetime.now().strftime("%H:%M:%S")


def minutes_seconds(seconds):
    return "%d:%02d" % divmod(max(0, int(seconds)), 60)


def status_line(text):
    # rewrites one line in place, so the tester sees a running timer
    print("\r        " + text.ljust(70), end="", flush=True)


def cmd_wait_prompt(phone, args):
    started = time.monotonic()
    print("        Started at %s. The pre-warning is due about 10 minutes after the phone" % clock())
    print("        was last used; the script gives up after %d minutes." % args.minutes)
    print("        Do not unlock the phone: an unlock answers the pre-warning.")
    deadline = started + args.minutes * 60
    while time.monotonic() < deadline:
        state = phone.prompt_state()
        if state != PROMPT_NONE:
            status_line("")
            print("\r        %s, after %s: the pre-warning is up. %s"
                  % (clock(), minutes_seconds(time.monotonic() - started), state))
            return
        # look at the phone every five seconds, move the timer every second
        for _ in range(5):
            status_line("waiting for %s, no pre-warning yet"
                        % minutes_seconds(time.monotonic() - started))
            time.sleep(1)
    print()
    raise Failure("no pre-warning after %d min. Is monitoring on in KeepAlive?" % args.minutes)


def pause(minutes, why):
    """Wait a fixed time with a countdown. Enter is not needed; Ctrl+C stops the run."""
    seconds = minutes * 60
    end = time.monotonic() + seconds
    finish = datetime.fromtimestamp(time.time() + seconds).strftime("%H:%M:%S")
    print("        Started at %s, goes on at %s. %s" % (clock(), finish, why))
    while time.monotonic() < end:
        status_line("%s left" % minutes_seconds(end - time.monotonic()))
        time.sleep(1)
    status_line("")
    print("\r        %s: time is up." % clock())


def cmd_poke(phone, args):
    if args.what == "volume":
        for _ in range(3):
            phone.shell("input", "keyevent", "KEYCODE_VOLUME_DOWN")
            time.sleep(1)
        print("Pressed volume down three times.")
    elif args.what == "shade":
        phone.shell("cmd", "statusbar", "expand-notifications")
        time.sleep(3)
        phone.shell("cmd", "statusbar", "collapse")
        print("Opened the notification shade for three seconds.")
    else:
        phone.shell(
            "cmd", "notification", "post", "-t", "hw-test",
            "hw-test-%d" % int(time.time()), "A_notification_from_another_app",
        )
        print("Posted a notification from the shell.")
    time.sleep(2)
    print("prompt: %s; alarm service: %s" % (phone.prompt_state(), phone.alarm_service()))


def result_dir(phone, args):
    run = "%s-%s-%s" % (
        datetime.now().strftime("%Y%m%d"),
        re.sub(r"[^A-Za-z0-9]+", "_", phone.prop("ro.product.model")),
        phone.prop("ro.build.version.release"),
    )
    directory = Path(args.out) / run / re.sub(r"[^A-Za-z0-9_-]+", "_", args.id)
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def write(path, text):
    path.write_text(text, encoding="utf-8")


def save_dumps(phone, directory):
    write(directory / "dumpsys-audio.txt", phone.dumpsys_audio())
    write(directory / "notifications.txt", phone.dumpsys_notification())
    write(directory / "services.txt", phone.dumpsys_services())
    write(directory / "telecom.txt", phone.shell("dumpsys", "telecom"))
    # empty on release builds, which strip their log calls
    logcat = phone.adb("logcat", "-d", "-v", "threadtime")
    write(
        directory / "logcat.txt",
        "".join(line + "\n" for line in logcat.splitlines() if LOGCAT_TAGS.search(line)),
    )


def cmd_snapshot(phone, args):
    directory = result_dir(phone, args)
    state = "\n".join(phone.state_lines())
    write(directory / "state.txt", state + "\n")
    save_dumps(phone, directory)
    print(state)
    print("saved to %s" % directory)


def cmd_record(phone, args):
    record_into(phone, args, result_dir(phone, args))


def record_into(phone, args, directory):
    # a case can record more than once: each recording keeps its own files
    number = len(list(directory.glob("samples*.tsv"))) + 1
    tag = "" if number == 1 else "-%d" % number
    uid = phone.uid()
    state = "\n".join(phone.state_lines())
    write(directory / "state.txt", state + "\n")
    print(state)
    print("\nSampling for %d s. Listen now: speaker, headset, restarts." % args.seconds)

    samples = []
    player_lines = []
    end = time.monotonic() + args.seconds
    while time.monotonic() < end:
        started_at = time.monotonic()
        players = parse_alarm_players(phone.dumpsys_audio(), uid)
        player_lines += players
        samples.append(
            (
                datetime.now().strftime("%H:%M:%S"),
                phone.prompt_state(),
                phone.alarm_service(),
                sum(1 for p in players if "state:started" in p),
                sorted(set(re.findall(r"piid:\d+", " ".join(players)))),
            )
        )
        status_line("recording, %s left" % minutes_seconds(end - time.monotonic()))
        time.sleep(max(0.0, 1.0 - (time.monotonic() - started_at)))
    status_line("")
    print("\r", end="")

    rows = ["time\tprompt\tservice\tplayers_started\tplayer_ids"]
    rows += ["%s\t%s\t%s\t%d\t%s" % (t, p, s, n, " ".join(ids)) for t, p, s, n, ids in samples]
    write(directory / ("samples" + tag + ".tsv"), "\n".join(rows) + "\n")
    write(directory / ("players" + tag + ".txt"), "".join(line + "\n" for line in player_lines))
    save_dumps(phone, directory)

    summary = summarise(samples)
    write(directory / ("summary" + tag + ".txt"), "\n".join(summary) + "\n")
    print("\nsummary for %s:" % args.id)
    print("\n".join("  " + line for line in summary))
    print(HOW_TO_READ)
    print("saved to %s" % directory)


# ---- guided runs ---------------------------------------------------------------------
#
# A case is a list of steps. The script does what it can and tells the tester what
# is left to do by hand:
#   ("do", text)            the tester does it and presses Enter
#   ("ask", text)           a yes/no question; the answer is saved as the result
#   ("ask", text, choices)  a question with its own answers to pick from
#   ("ask", text, TEXT)     a question answered in the tester's own words
#   ("require", text, choices, stopper, why)  a question; the case stops with why
#                           when the answer starts with stopper
#   ("ask", text, choices, key)  as above; later steps can use the answer under key
#   ("ask-if", key, on_call_screen, text, choices)  asked only when the answer under key
#                           says the call screen was on top (True) or was not (False)
#   ("set", what, value)    as the set command
#   ("lock",)  ("wait",)    lock the phone, wait for the prompt
#   ("answer",)             the tester answers the prompt; the script waits until it is gone
#   ("pause", minutes, why) wait a fixed time, with a countdown
#   ("record", seconds)     as the record command
#   ("poke", what)          as the poke command
#   ("show",)               print the prompt and the alarm service
#   ("snapshot",)           save the dumps

TEXT = "text"
YES_NO = ("yes", "no")
# a switch that is off looks grey but can be tapped: that is "off". "locked" is a
#  switch that does not react to a tap
SWITCH = (
    "on",
    "off",
    "locked on: shows on and cannot be changed",
    "locked off: shows off and cannot be changed",
    "there is no such switch",
)
ON_TOP = (
    "the phone app's call screen",
    "KeepAlive's pre-warning",
    "Android's unlock prompt (fingerprint, PIN, pattern or password)",
    "the plain lock screen",
)
CALLER = (
    "clearly, with the buttons to answer",
    "only blurred or dimmed, behind what is on top",
    "not at all",
)
REACHED = (
    "it was there at once, without doing anything first",
    "after going back once",
    "after going back twice",
    "only after unlocking the phone",
    "I never got to it",
)
HOW_LOUD = ("not at all", "quiet", "medium", "loud")
LOUDER = ("louder", "unchanged", "quieter")
BACK = ("the call screen", "the pre-warning", "Android's unlock prompt", "the lock screen",
        "the home screen or an app")

SETUP_FIRST = ("do", "Open KeepAlive on the phone and check four things. Nothing to wait for yet.\n"
               "         a) The only SMS contact is a test number, not a real emergency contact.\n"
               "         b) The check period is 0.17 hours.\n"
               "         c) The waiting time for confirmation is 10 minutes.\n"
               "         d) Monitoring is switched on.\n"
               "       If one of them is not so, set it now.")
RING = [("lock",), ("wait",)]


# the call cases are about a call that meets KeepAlive's window over the lock screen.
#  without the window every phone app shows the call, and the case would say nothing
WINDOW_THERE = (
    "require",
    "Look at the phone, do not touch it. Is KeepAlive's big 'Are you there?' window with\n"
    "       the 'I'm OK' button on the screen?",
    ("yes, the big window is there",
     "no, the screen is dark and only the alarm sounds",
     "no, the lock screen is on, with the alarm sounding"),
    "no",
    "KeepAlive's window is not showing, so this case would say nothing about the phone app.\n"
    "       Tap the notification or unlock to end the pre-warning, switch 'Show full-screen Are you\n"
    "       there? prompt' ON in KeepAlive > Settings, and start the case again.",
)


def call_steps(label):
    """One call during the pre-warning, looked at in the order a tester can follow.

    Voicemail ends a ringing call after a short while, so the tester may call again at
    any point. Going back comes before unlocking: once unlocked, the rest cannot be seen.
    """
    return [
        ("do", "Call the test phone from the second phone.\n"
               "       Voicemail may take the call after a while. Whenever it stops ringing, just call\n"
               "       again: every question is about a call that is ringing at that moment.\n"
               "       Let it ring. Do NOT answer the call and do NOT unlock the phone (fingerprint, PIN,\n"
               "       pattern or password) until a question asks for it."),
        ("snapshot",),
        ("ask", "%s: just before the call came in, the screen was" % label,
         ("dark", "on, showing the lock screen", "on, showing KeepAlive's pre-warning window")),
        ("ask", "%s: while it rings, what is ON TOP, the thing you would touch first?" % label, ON_TOP,
         "on_top"),
        # with the call screen on top there is nothing to swipe away: one question is left
        ("ask-if", "on_top", True, "%s: now answer the call: tap the answer button. Does the call\n"
                   "       open without unlocking the phone?" % label, YES_NO),
        ("ask-if", "on_top", False, "%s: is the caller visible?" % label, CALLER),
        ("ask-if", "on_top", False, "%s: go back once (swipe back). Where does it lead?" % label, BACK),
        ("ask-if", "on_top", False, "%s: go back once more. Where does it lead?" % label, BACK),
        ("ask-if", "on_top", False,
         "%s: how did you get to a button that answers the call? Unlock the phone\n"
         "       only if going back twice did not get you there." % label, REACHED),
        ("phoneapp-after",),
        ("do", "End the call: hang up on the second phone."),
    ]
HEADSET_ON = ("headset", True)
HEADSET_OFF = ("headset", False)
ANSWER = ("answer",)
RESTORE = [("set", "ringer", "normal"), ("set", "dnd", "off")]

def volume_grid():
    """Every combination of three alarm and three media volumes, within one pre-warning.

    The media volume is the outer loop, so that the headset changes in three clear
    steps and the alarm volume is compared at each of them.
    """
    steps = []
    for media in ("3", "13", "25"):
        for alarm in ("1", "4", "7"):
            label = "alarm %s, media %s" % (alarm, media)
            steps += [
                ("set", "media-volume", media),
                ("set", "alarm-volume", alarm),
                ("levels",),
                ("ask", "%s: the HEADSET is" % label, HOW_LOUD),
                ("ask", "%s: the phone's SPEAKER is" % label, HOW_LOUD),
            ]
    return steps


CASES = {
    "SETUP": ("SET-01 to SET-04 on a fresh install", [
        ("do", "Install the build under test and open it. Do not grant anything yet."),
        ("do", "Tap 'Grant permissions' once and answer every request that follows."),
        ("ask", "SET-01: did the requests follow one another without a second tap?"),
        ("do", "Add an SMS test contact, before any prompt has appeared."),
        ("ask", "SET-02: was the SMS permission requested when you added the contact?"),
        ("ask", "SET-04: was a permission blocked until 'Allow restricted settings'?"),
        ("ask", "SET-04: if it was blocked, how did you find out what to do?", TEXT),
        ("ask", "SET-03: did the app ask about anything to do with battery or unused apps?",
         ("no", "yes, to stop Android from removing permissions of unused apps",
          "yes, about background activity or battery restriction", "yes, something else")),
        ("do", "Set the check period to 0.17 hours and the waiting time to 10 minutes. Turn monitoring on."),
        ("snapshot",),
        ("do", "Now run 'prepare': it grants whatever is still missing for the other cases."),
    ]),
    "SND-02": ("Silent mode, no headset: the alarm rings", [
        SETUP_FIRST, HEADSET_OFF, ("set", "ringer", "silent")] + RING + [
        ("record", 60),
        ("ask", "Did the speaker ring the whole time?"),
        ("ask", "Did the phone vibrate?"),
        ANSWER] + RESTORE),
    "SND-02-OFF": ("Silent mode with 'ring in silent mode' off: no sound", [
        SETUP_FIRST, HEADSET_OFF,
        ("do", "In KeepAlive's settings turn 'Sound the alarm in silent mode' off."),
        ("set", "ringer", "silent")] + RING + [
        ("record", 30),
        ("ask", "Was the phone silent, with the prompt on the screen?"),
        ANSWER,
        ("do", "Turn 'Sound the alarm in silent mode' on again.")] + RESTORE),
    "SND-04-SILENT": ("Silent mode with a headset: speaker and headset, no restarts", [
        SETUP_FIRST, HEADSET_ON, ("set", "ringer", "silent")] + RING + [
        ("do", "Listen for two minutes: speaker, headset, and whether the sound restarts."),
        ("record", 120),
        ("ask", "Did the speaker play?"),
        ("ask", "Did the headset play?"),
        ("ask", "Was the sound continuous, without restarts or stutter?"),
        ANSWER] + RESTORE),
    "SND-04-NORMAL": ("Normal mode with a headset: speaker and headset, no restarts", [
        SETUP_FIRST, HEADSET_ON, ("set", "ringer", "normal")] + RING + [
        ("do", "Listen for two minutes: speaker, headset, and whether the sound restarts."),
        ("record", 120),
        ("ask", "Did the speaker play?"),
        ("ask", "Did the headset play?"),
        ("ask", "Was the sound continuous, without restarts or stutter?"),
        ANSWER]),
    "SND-06": ("Alarm volume zero: the notification sound takes over", [
        SETUP_FIRST, HEADSET_OFF,
        ("do", "On the phone pull the alarm volume slider all the way down."),
        ("show",),
        ("ask", "Does the slider go all the way to zero?",
         ("yes", "no, it stops above zero (then stop this case with Ctrl+C)"))] + RING + [
        ("record", 30),
        ("ask", "What did you hear?",
         ("nothing", "one short notification sound", "a notification sound that repeats", "the alarm")),
        ("ask", "Did anything on the phone warn you that alarms are muted?"),
        ANSWER,
        ("do", "Put the alarm volume back.")]),
    "STP": ("STP-01, STP-02, SND-05: nothing but an answer stops the alarm", [
        SETUP_FIRST, HEADSET_OFF, ("set", "ringer", "normal")] + RING + [
        ("poke", "volume"),
        ("do", "Press the real volume keys as well."),
        ("ask", "STP-01: did the alarm keep ringing?"),
        ("poke", "shade"),
        ("do", "Pull the notification shade down by hand and tap the prompt's notification area."),
        ("ask", "STP-02: did the alarm keep ringing?"),
        ("poke", "notification"),
        ("do", "Let another app notify: send yourself a message."),
        ("ask", "SND-05: did the alarm keep ringing?"),
        ANSWER]),
    "STP-03": ("Unlocking ends the prompt at once", [
        SETUP_FIRST,
        ("do", "In KeepAlive make sure no apps to monitor are selected.")] + RING + [
        ("do", "Unlock the phone the way you normally do. Do not tap 'I'm OK'."),
        ("show",),
        ("ask", "Did the prompt and the sound end at once?"),
        ("lock",),
        ("pause", 12, "Leave the phone locked: this is the time in which an alert would go out."),
        ("ask", "Did any alert SMS go out? (It must not.)")]),
    "CAL-01": ("A call during the prompt: KEEP-05, CAL-01, CAL-02, CAL-03", [
        SETUP_FIRST, HEADSET_OFF, ("set", "ringer", "normal"),
        ("do", "In KeepAlive > Settings make sure 'Show full-screen Are you there? prompt' is ON."),
        ("do", "Have a second phone ready to call this one.")] + RING + [WINDOW_THERE]
        + call_steps("CAL-01/02") + [
        ("ask", "KEEP-05: did the alarm stop when the call came in?"),
        ("record", 30),
        ("ask", "CAL-01: did the prompt and the alarm come back after the call?"),
        ("do", "Call again, answer the call, and unlock the phone during the call.\n"
               "       (After the unlock the call goes on in the background and its screen may go away:\n"
               "       that is normal.)"),
        ("ask", "CAL-03: during the call, after the unlock, does KeepAlive's 'Are you there?' window\n"
                "       come up and cover the screen?",
         ("no, KeepAlive shows nothing during the call", "yes, its window covers the screen",
          "yes, but only as a notification")),
        ("do", "Hang up."),
        ANSWER]),
    "CAL-02": ("A call with the phone app's full-screen notifications off, then on", [
        SETUP_FIRST, HEADSET_OFF, ("set", "ringer", "normal"),
        ("do", "In KeepAlive > Settings make sure 'Show full-screen Are you there? prompt' is ON."),
        ("phoneapp",),
        ("ask", "a) What is the phone app called on the phone, and which version is it?", TEXT),
        ("ask", "b) The phone app's full-screen notifications switch:", SWITCH, "fsi_switch"),
        ("ask", "c) The phone app's normal notifications switch:", SWITCH),
        ("fsi", "off"),
        ("do", "Have a second phone ready to call this one.")] + RING + [WINDOW_THERE]
        + call_steps("OFF") + [
        ANSWER,
        ("fsi", "on")] + RING + [WINDOW_THERE] + call_steps("ON") + [
        ("record", 30),
        ("ask", "ON: did the pre-warning and the alarm come back after the call?"),
        ANSWER,
        ("do", "To compare phone apps, change the default under Settings > Apps > Default apps > "
               "Phone app and run CAL-02 again. Each run gets its own folder.")]),
    "CAL-02-OVERLAY": ("A call with the phone app allowed to display over other apps", [
        SETUP_FIRST, HEADSET_OFF, ("set", "ringer", "normal"),
        ("phoneapp-after",),
        ("fsi", "on"),
        ("overlay", "on"),
        ("do", "Have a second phone ready to call this one.")] + RING + call_steps("OVERLAY") + [
        ANSWER,
        ("overlay", "restore")]),
    "CAL-02-NOPROMPT": ("A call while KeepAlive's own full-screen prompt is switched off", [
        SETUP_FIRST, HEADSET_OFF, ("set", "ringer", "normal"),
        ("phoneapp-after",),
        ("fsi", "on"),
        ("do", "In KeepAlive > Settings switch OFF the switch\n"
               "         'Show full-screen Are you there? prompt'\n"
               "         (German: 'Vollbild-Sind Sie da?-Abfrage anzeigen').\n"
               "       With it off the pre-warning is only a notification with the alarm sound:\n"
               "       no KeepAlive window over the lock screen."),
        ("do", "Have a second phone ready to call this one.")] + RING + [
        ("require", "Look at the phone, do not touch it. Is KeepAlive's big 'Are you there?' window with\n"
                    "       the 'I'm OK' button on the screen?",
         ("no, the screen is dark and only the alarm sounds",
          "no, the lock screen is on, with the alarm sounding",
          "yes, the big window is there"),
         "yes",
         "KeepAlive's full-screen prompt is still on, so this case would test nothing new.\n"
         "       Tap 'I'm OK', switch the setting off in KeepAlive > Settings, and start the case again.")
        ] + call_steps("Prompt window off") + [
        ANSWER,
        ("do", "In KeepAlive > Settings switch 'Show full-screen Are you there? prompt' ON again.")]),
    "SND-HEADSET": ("Headset: does the speaker ring too, and what makes the headset louder", [
        SETUP_FIRST, HEADSET_ON, ("set", "ringer", "normal"),
        ("do", "Both play the same sound, so they are judged one after the other.\n"
               "       From here on do not change any volume by hand: the script changes one at a time.\n"
               "       Have the headset within reach and something to muffle the phone (a cushion)."),
        # the speaker as quiet as the phone allows, so that the headset can be heard
        ("set", "alarm-volume", "1"), ("set", "media-volume", "3")] + RING + [
        ("show",),
        ("ask", "Part 1, the speaker. Headset off your ears. Does the phone's speaker ring?"),
        ("do", "Keep the headset away. The script now turns the ALARM volume up, nothing else."),
        ("set", "alarm-volume", "7"),
        ("show",),
        ("ask", "Alarm volume up: the phone's speaker is now", LOUDER),
        ("record", 20),
        ("ask", "Is the speaker's sound continuous, without restarts or stutter?"),
        ("do", "Part 2, the headset. The script turns the speaker down again. Put the phone under\n"
               "       the cushion, or as far away as the headset still works, and put the headset on."),
        ("set", "alarm-volume", "1"),
        ("show",),
        ("ask", "How loud does the headset play?", HOW_LOUD),
        ("do", "Keep the headset on. The script now turns the MEDIA volume up, nothing else."),
        ("set", "media-volume", "25"),
        ("show",),
        ("ask", "Media volume up: the headset is now", LOUDER),
        ("ask", "Media volume up: the phone's speaker is now", LOUDER),
        ("ask", "Is the headset's sound continuous now, without restarts or stutter?"),
        ("do", "Keep the headset on, but not pressed to your ears: it may get very loud.\n"
               "       The script now turns the ALARM volume up, nothing else."),
        ("set", "alarm-volume", "7"),
        ("show",),
        ("ask", "Alarm volume up: the headset is now", LOUDER),
        ("ask", "Alarm volume up: the phone's speaker is now", LOUDER),
        ("record", 20),
        ("ask", "Part 3. On the LOCKED phone, press a volume key. Which volumes does the panel let\n"
                "       you change by hand? (for example: only media, with a Bluetooth sign)", TEXT),
        ANSWER,
        ("set", "alarm-volume", "restore"), ("set", "media-volume", "restore")]),
    "SND-VOLUMES": ("Headset and speaker at nine volume settings, in one pre-warning", [
        SETUP_FIRST, HEADSET_ON, ("set", "ringer", "normal"),
        ("do", "This takes about five minutes once the pre-warning rings. Do not change any volume\n"
               "       by hand. Keep the headset at your ear but not pressed on: some steps are very loud.\n"
               "       Judge the headset and the speaker separately, lifting the headset if you need to."),
        ("set", "alarm-volume", "1"), ("set", "media-volume", "3")] + RING + [
        ("show",)] + volume_grid() + [
        ("record", 10),
        ANSWER]),
    "SND-VOLUMES-CLOCK": ("The same nine volume settings with a clock alarm, no waiting", [
        HEADSET_ON, ("set", "ringer", "normal"),
        ("do", "This needs no pre-warning: a clock alarm plays on the same alarm channel.\n"
               "       In the clock app switch off anything that changes the volume by itself\n"
               "       (rising volume, its own alarm volume slider), and note the app's name."),
        ("ask", "Which clock app and version is it?", TEXT),
        ("set", "alarm-volume", "1"), ("set", "media-volume", "3"),
        ("do", "Set an alarm for one or two minutes from now and lock the phone. Do not change any\n"
               "       volume by hand. Keep the headset at your ear but not pressed on.\n"
               "       Press Enter as soon as the alarm rings."),
        ("show",)] + volume_grid() + [
        ("do", "Stop the alarm on the phone.")]),
    "CON-02": ("After the waiting time: CON-02 and PST-01", [
        SETUP_FIRST,
        ("do", "Set up two enabled test contacts and one disabled one. Have their phones at hand.")] + RING + [
        ("pause", 11, "Do not answer the pre-warning: the waiting time has to run out."),
        ("snapshot",),
        ("ask", "CON-02: how many alert SMS did the first enabled contact get?", ("none", "one", "more than one")),
        ("ask", "CON-02: how many did the second enabled contact get?", ("none", "one", "more than one")),
        ("ask", "CON-02: how many did the disabled contact get?", ("none", "one", "more than one")),
        ("ask", "PST-01: what does the phone show and play after the alert?", TEXT),
        ("do", "Unlock the phone and turn monitoring on again.")]),
    "SYS-07": ("No SIM: does KeepAlive tell the user that no alert can be sent", [
        ("do", "Use a phone without a SIM, or take the SIM out (or switch it off under\n"
               "       Settings > Network & internet > SIMs). Leave Wi-Fi on."),
        ("show",),
        ("do", "Open KeepAlive with an SMS contact set and monitoring on."),
        ("ask", "Does the main screen say anywhere that no alert SMS can be sent?"),
        ("ask", "Is there a notification from KeepAlive about it?"),
        ("do", "In KeepAlive's settings send a test alert SMS."),
        ("ask", "What does the app show after the test?", TEXT)] + RING + [
        ("pause", 11, "Do not answer the pre-warning: the waiting time has to run out."),
        ("snapshot",),
        ("ask", "What does the phone show and play after the waiting time ran out?", TEXT),
        ("ask", "Does anything tell the user that the alert was NOT sent?"),
        ("do", "Unlock the phone, put the SIM back if you took it out, and turn monitoring on again.")]),
    "SYS-02-NOSERVICE": ("No service when the alert is due: radio on, but no network", [
        SETUP_FIRST,
        ("do", "Airplane mode is not the same as no service: here the radio stays on and finds no\n"
               "       network. In practice this needs a blockout (Faraday) bag, or a place that is known\n"
               "       to have no reception. A bag with a USB feed-through keeps adb; in a plain one the\n"
               "       script loses the phone, which is fine: it only needs it before and after.\n"
               "       Leave Wi-Fi as it is in daily use, and note whether it was on.")] + RING + [
        ("snapshot",),
        ("do", "Put the ringing phone into the bag, or take it to the place without reception.\n"
               "       Do not answer the pre-warning. Press Enter when it is in there."),
        ("pause", 15, "The alert falls due while the phone has no service."),
        ("do", "Take the phone out, into reception. Do not unlock it yet. Reconnect the cable."),
        ("pause", 5, "The phone gets time to send what it could not send."),
        ("snapshot",),
        ("ask", "After the phone had service again:",
         ("the alert SMS arrived", "no SMS, but the phone said it failed", "no SMS and no message")),
        ("ask", "What does the phone show about the alert?", TEXT),
        ("do", "Unlock the phone and turn monitoring on again.")]),
    "SYS-02": ("Airplane mode when the alert is due (needs USB, not Wi-Fi debugging)", [
        SETUP_FIRST] + RING + [
        ("set", "airplane", "on"),
        ("pause", 15, "Do not answer the pre-warning: the alert falls due while the phone is offline."),
        ("snapshot",),
        ("ask", "What does the phone show while it cannot send?", TEXT),
        ("set", "airplane", "off"),
        ("pause", 5, "The phone gets time to send what it could not send."),
        ("snapshot",),
        ("ask", "After the network came back:",
         ("the alert SMS arrived", "no SMS, but the phone said it failed", "no SMS and no message")),
        ("do", "Unlock the phone and turn monitoring on again.")]),
    "SYS-01": ("Reboot: the prompt before the first unlock, answered by the unlock", [
        SETUP_FIRST,
        ("do", "Restart the phone by hand. Do NOT unlock it. Press Enter once it shows the lock screen."),
        ("pause", 12, "Do not unlock: the pre-warning should come before the first unlock."),
        ("ask", "Did the prompt appear and ring before the first unlock?"),
        ("show",),
        ("ask", "The line above, read before the unlock:",
         ("shows the prompt as posted", "shows no prompt", "is empty or an error: adb did not answer")),
        ("do", "Unlock the phone."),
        ("ask", "Was the prompt answered by the unlock, with no alert SMS afterwards?"),
        ("snapshot",)]),
    "SYS-01-ALERT": ("Reboot: the alert SMS goes out before the first unlock", [
        SETUP_FIRST,
        ("do", "This is the hard case for the permissions: before the first unlock the phone's\n"
               "       storage is still locked, and the alert has to be sent all the same.\n"
               "       It needs a SIM that works without its PIN after a restart: a SIM with a PIN lock\n"
               "       stays locked until the PIN is entered, and then no SMS can go out at all.\n"
               "       Have the contact's phone at hand."),
        ("ask", "Does the SIM ask for a PIN after a restart?",
         ("no, it has no PIN lock", "yes (then the alert cannot be sent: note it and go on)")),
        ("do", "Restart the phone by hand. Do NOT unlock it. Press Enter once it shows the lock screen."),
        ("pause", 12, "Do not unlock: the pre-warning should come before the first unlock."),
        ("ask", "Did the prompt appear and ring before the first unlock?"),
        ("pause", 12, "Still do not unlock or answer: the waiting time has to run out."),
        ("ask", "Did the contact's phone get the alert SMS, with the test phone never unlocked?",
         ("yes, one alert SMS", "yes, more than one", "no")),
        ("ask", "What does the locked phone show and play now?", TEXT),
        ("do", "Unlock the phone."),
        ("snapshot",),
        ("ask", "After the unlock: does the app say that the alert was sent, or that it failed?", TEXT),
        ("do", "Turn monitoring on again.")]),
}


def full_screen_reading(phone, dialer):
    """'on', 'off' or 'unset': the phone app's full-screen notifications as adb reports them."""
    modes = re.findall(
        r"USE_FULL_SCREEN_INTENT: (\w+)",
        phone.shell("cmd", "appops", "get", dialer, "USE_FULL_SCREEN_INTENT"),
    )
    if any(mode in ("ignore", "deny", "errored") for mode in modes):
        return "off"
    return "on" if "allow" in modes else "unset"


def switch_full_screen(phone, on, answers, progress):
    """Bring the phone app's full-screen notifications to on or off.

    The tester is only asked to act when the phone does not end up as wanted. What
    the tester saw on the phone earlier in the run is taken into account.
    """
    want = "ON" if on else "OFF"
    where = "Settings > Apps > Special app access > Full-screen notifications"
    dialer = phone.default_dialer()
    seen = progress.get("fsi_switch", "")              # the tester's answer to question b)
    seen_locked = seen.startswith("locked")
    seen_as_wanted = seen == ("on" if on else "off") or seen.startswith("locked %s" % ("on" if on else "off"))

    if not dialer:
        answers.append("full-screen notifications: %s, by hand" % want)
        if seen_as_wanted and not progress.get("fsi_changed"):
            print("script: full-screen notifications are already %s, as you saw. Nothing to do." % want)
            return
        print("YOU: The script does not know the phone app, so do this by hand:")
        print("       %s. Switch the phone app %s." % (where, want))
        input("       Press Enter when the switch is %s. " % want)
        progress["fsi_changed"] = True
        return

    def raw():
        return " | ".join(
            line.strip() for line in
            phone.shell("cmd", "appops", "get", dialer, "USE_FULL_SCREEN_INTENT").strip().splitlines()
        )

    before, raw_before = full_screen_reading(phone, dialer), raw()
    # Android keeps this access per app and per uid. The switch in the settings sets
    #  one and a plain "appops set" the other, so both are set: otherwise one of them
    #  can go on refusing while the switch on the phone shows the opposite
    mode = "allow" if on else "ignore"
    phone.shell("cmd", "appops", "set", dialer, "USE_FULL_SCREEN_INTENT", mode)
    phone.shell("cmd", "appops", "set", "--uid", dialer, "USE_FULL_SCREEN_INTENT", mode)
    after = full_screen_reading(phone, dialer)
    took = after == ("on" if on else "off")
    answers.append("full-screen notifications: wanted %s, phone reported %s before and %s after the script"
                   % (want, before, after))
    answers.append("  phone's words before: %s\n  phone's words after:  %s" % (raw_before, raw()))

    if took and seen_as_wanted and not progress.get("fsi_changed"):
        print("script: full-screen notifications for the phone app are %s, as you saw on the phone;" % want)
        print("        the script has made sure of it. Nothing to do.")
    elif took and seen_locked:
        print("script: full-screen notifications for the phone app are now %s for Android." % want)
        print("        You saw the switch locked, so it may still look the same on the phone")
        print("        and cannot be changed there. Nothing to do.")
    elif took:
        print("script: switched full-screen notifications for the phone app %s; the phone confirms." % want)
        print("        Nothing to do. (To see it: %s.)" % where)
    else:
        print("script: tried to switch full-screen notifications for the phone app %s, but the phone" % want)
        print("        still reports '%s'." % after)
        print("YOU: Switch it %s by hand: %s > the phone app." % (want, where))
        answer = ask("Could you switch it %s?" % want,
                     ("yes, it is %s now" % want, "no, the switch cannot be changed", "no, there is no such switch"))
        answers.append("  by hand -> %s" % answer)
        answers.append("  phone's words after that: %s (reads as %s)" % (raw(), full_screen_reading(phone, dialer)))
        if full_screen_reading(phone, dialer) != ("on" if on else "off"):
            print("        WARNING: the phone still reports '%s'. The result of this part cannot"
                  % full_screen_reading(phone, dialer))
            print("        be trusted. It is noted in result.txt.")
            answers.append("  WARNING: not in the wanted state, this part of the result cannot be trusted")
    progress["fsi_changed"] = True


def switch_overlay(phone, what, answers, progress):
    """Allow the phone app to display over other apps, or put that back as it was."""
    op = "SYSTEM_ALERT_WINDOW"
    dialer = phone.default_dialer()
    if not dialer:
        raise Failure("the script does not know the phone app, so it cannot run this case")

    def raw():
        return " | ".join(
            line.strip() for line in phone.shell("cmd", "appops", "get", dialer, op).strip().splitlines()
        )

    if what == "restore":
        mode = progress.get("overlay_before", "default")
        phone.shell("cmd", "appops", "set", dialer, op, mode)
        phone.shell("cmd", "appops", "set", "--uid", dialer, op, mode)
        print("script: put the phone app's 'display over other apps' back to how it was (%s)." % mode)
        answers.append("display over other apps put back: %s" % raw())
        return

    asks_for_it = "android.permission.SYSTEM_ALERT_WINDOW" in phone.shell("dumpsys", "package", dialer)
    before = raw()
    answers.append("display over other apps before: %s (the app asks for it: %s)"
                   % (before, "yes" if asks_for_it else "no"))
    if not asks_for_it:
        raise Failure(
            "the phone app does not ask for 'display over other apps', so Android cannot grant it.\n"
            "       This access plays no part for this phone app. That is the result of this case."
        )
    if appop_allowed(phone.shell("cmd", "appops", "get", dialer, op), op):
        raise Failure(
            "the phone app is already allowed to display over other apps, and was during the earlier\n"
            "       runs. A call with it allowed has been tested: that is the result of this case."
        )
    progress["overlay_before"] = "default"
    phone.shell("cmd", "appops", "set", dialer, op, "allow")
    phone.shell("cmd", "appops", "set", "--uid", dialer, op, "allow")
    after = raw()
    answers.append("display over other apps after the script: %s" % after)
    if appop_allowed(phone.shell("cmd", "appops", "get", dialer, op), op):
        print("script: the phone app may now display over other apps; the phone confirms.")
        print("        Nothing to do. The script puts it back at the end.")
    else:
        print("script: tried to allow the phone app to display over other apps; the phone says '%s'." % after)
        print("YOU: Allow it by hand: Settings > Apps > Special app access > Display over other apps")
        print("       > the phone app.")
        answer = ask("Could you allow it?", ("yes, it is allowed now", "no, the switch cannot be changed",
                                             "no, the phone app is not in that list"))
        answers.append("  by hand -> %s; phone says: %s" % (answer, raw()))
        if not answer.startswith("yes"):
            raise Failure("the access could not be granted, so this case cannot run. That is its result.")


APP_LOG_FILES = ("files/app_debug_logs.txt",)


def fetch_app_log(phone, directory):
    """Save KeepAlive's own debug log next to the results, or say how to get it.

    The log is in the app's private storage. adb can read it from a debug build only;
    from a release build the tester copies it in the app.
    """
    for name in APP_LOG_FILES:
        text = phone.shell("run-as", phone.package, "cat", name)
        if text.strip() and "run-as:" not in text and "No such file" not in text:
            write(directory / "keepalive-debug-log.txt", text)
            print("KeepAlive's own debug log is saved as keepalive-debug-log.txt.")
            return True
    print("\nYOU: One more thing, KeepAlive's own debug log. It says what the app did during the")
    print("       test, and the script cannot read it from this build:")
    print("       1. Open KeepAlive > the three dots at the top right > Debug Logs.")
    print("       2. Tap the copy button, and send the text to yourself (mail, a note).")
    print("       3. Save it as keepalive-debug-log.txt in the folder named above, and pass it")
    print("          on together with result.txt. Its times are in UTC.")
    return False


# after an answer the app cannot post a new pre-warning sooner than its shortest check
#  period of ten minutes. one that shows up earlier is the old one coming back
EARLIEST_NEW_PROMPT_S = 5 * 60


def poll(seconds, done, text):
    """Wait until done() is true, at most the given time, with a running timer."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if done():
            status_line("")
            print("\r", end="")
            return True
        status_line("%s (%s)" % (text, minutes_seconds(end - time.monotonic())))
        time.sleep(1)
    status_line("")
    print("\r", end="")
    return done()


def wait_until_answered(phone, progress):
    """Have the tester answer the pre-warning and see that it is really gone.

    A pre-warning that is left up is found again by the next wait at once, and the
    case would go on with the old one. During a call the app hides the pre-warning
    and brings it back afterwards, so a hidden one is given time to return.
    """
    def call_over():
        return parse_call_state(phone.shell("dumpsys", "telephony.registry")) != "in a call"

    def up():
        return phone.prompt_state() != PROMPT_NONE

    if not call_over():
        print("YOU: End the call first.")
        poll(120, call_over, "waiting for the call to end")
    if not up():
        # hidden for a call, or already answered: look for a while before believing it
        poll(25, up, "checking whether the pre-warning comes back after the call")
    if up():
        print("YOU: Answer the pre-warning now: tap 'I'm OK'. The script goes on by itself once")
        print("       the pre-warning is gone. Nothing to press here.")
        if not poll(300, lambda: not up(), "waiting for you to tap 'I'm OK'"):
            print("       The script still sees a pre-warning. If it is gone on the phone, the script")
            input("       is misreading it: press Enter to go on. ")
        print("        %s: the pre-warning is answered." % clock())
    else:
        print("script: no pre-warning is up any more. Nothing to do.")
    progress["answered_at"] = time.monotonic()


def ask(question, choices):
    """Put a question to the tester and return the answer as text.

    With choices the tester types a number, and may add a note after it. Anything
    that is not a number is taken as the answer in the tester's own words.
    """
    print("YOU: %s" % question)
    if choices == TEXT:
        return input("       In your own words: ").strip() or "(no answer)"
    for number, choice in enumerate(choices, 1):
        print("         %d = %s" % (number, choice))
    while True:
        typed = input("       Type a number (a note may follow it), or your own words: ").strip()
        if not typed:
            print("       Please answer, or stop the run with Ctrl+C.")
            continue
        match = re.match(r"(\d+)\b[ .:,-]*(.*)", typed)
        if not match:
            return typed
        number, note = int(match.group(1)), match.group(2).strip()
        if 1 <= number <= len(choices):
            return choices[number - 1] + (" (%s)" % note if note else "")
        print("       There is no answer %d." % number)


def no_prompt_report(phone, directory):
    """What the phone says when the pre-warning did not come, printed and saved."""
    save_dumps(phone, directory)
    notifications = [
        line.strip() for line in phone.dumpsys_notification().splitlines()
        if "NotificationRecord" in line and phone.package in line
    ]
    alarms = [
        line.strip() for line in phone.shell("dumpsys", "alarm").splitlines()
        if phone.package in line
    ]
    write(directory / "alarms.txt", "\n".join(alarms) + "\n")
    lines = ["No pre-warning was seen by the script. The phone says:"]
    lines.append("  notifications of the app: %d" % len(notifications))
    lines += ["    " + line[:200] for line in notifications[:6]]
    lines.append("  alarms the app has set: %d" % len(alarms))
    lines += ["    " + line[:200] for line in alarms[:6]]
    print("\n".join(lines))
    print("\nTwo things decide what went wrong:")
    print("  1. Did the PHONE show or sound a pre-warning in this time? If yes, the script")
    print("     failed to see it: send the lines above.")
    print("  2. If not: open KeepAlive. What does the main screen say about the next check,")
    print("     and is the check period really 0.17 hours?")
    return "\n".join(lines)


def cmd_cases(phone, args):
    print("Guided cases. Start one with: run ID\n")
    for case_id, (title, _) in CASES.items():
        print("  %-18s %s" % (case_id, title))
    print("\nStart with SETUP on a fresh install. Each run asks what you saw and heard")
    print("and saves your answers with the recordings.")


def cmd_run(phone, args):
    case_id = args.id.upper()
    if case_id not in CASES:
        raise Failure("no guided case '%s'. Run 'cases' for the list." % args.id)
    title, steps = CASES[case_id]
    precheck(phone, case_id)
    phone.default_dialer()
    # the time keeps a second run of the same case, say with another phone app, apart
    args.id = "%s-%s" % (case_id, datetime.now().strftime("%H%M"))
    directory = result_dir(phone, args)
    answers = ["%s: %s" % (case_id, title), "\n".join(phone.state_lines()), ""]

    print("%s: %s" % (case_id, title))
    waits = sum(1 for step in steps if step[0] == "wait")
    print("%d steps. Ctrl+C stops the run." % len(steps))
    print("Lines with YOU are for you: do what they say on the phone, then press Enter,")
    print("or type what you saw. Lines with script are done for you; just watch.")
    if waits:
        print(
            "The script waits for the pre-warning %s, about 10 minutes each. Leave the phone\n"
            "locked and untouched while it waits. It tells you when to act." % (
                "once" if waits == 1 else "%d times" % waits)
        )
    print()
    progress = {"step": 0}
    for what, stream in (("alarm-volume", STREAM_ALARM), ("media-volume", STREAM_MUSIC)):
        number = volume_number(phone.stream_volume(stream))
        if number is not None:
            progress["initial " + what] = str(number)
    try:
        run_steps(phone, args, steps, directory, answers, progress)
        outcome = "finished"
    except (Failure, KeyboardInterrupt, EOFError) as stop:
        outcome = "STOPPED at step %d of %d: %s" % (
            progress["step"], len(steps), stop if isinstance(stop, Failure) else "stopped by the tester")
        raise
    finally:
        # also when the run stops early: the answers given so far are kept
        if "outcome" not in locals():
            outcome = "STOPPED at step %d of %d by an error of the script" % (progress["step"], len(steps))
        try:
            for what, stream in (("alarm-volume", STREAM_ALARM), ("media-volume", STREAM_MUSIC)):
                initial = progress.get("initial " + what)
                if initial is not None and volume_number(phone.stream_volume(stream)) != int(initial):
                    worked, _ = set_volume(phone, stream, initial)
                    print("script: %s put back to %s%s" % (what, initial, "" if worked else " FAILED: set it by hand"))
                    answers.append("%s put back to %s%s" % (what, initial, "" if worked else " (failed)"))
        except Exception:
            pass
        answers.append("\nrun %s at %s" % (outcome, clock()))
        write(directory / "result.txt", "\n".join(answers) + "\n")
        print("\nYour answers and the recordings are in %s" % directory)
        print("result.txt is the text to pass on (%s)." % outcome.split(":")[0])
        if case_id not in NO_PREWARNING:
            try:
                fetch_app_log(phone, directory)
            except Exception:
                pass
        if outcome != "finished":
            try:
                up = phone.prompt_state() != PROMPT_NONE
            except Exception:
                up = True
            if up:
                print("\nIMPORTANT: a pre-warning may still be up on the phone. Answer it with 'I'm OK'")
                print("now. If nobody answers, the alert SMS goes out and monitoring switches off.")


def run_steps(phone, args, steps, directory, answers, progress):
    case_id = args.id
    for number, step in enumerate(steps, 1):
        kind = step[0]
        progress["step"] = number
        if kind == "ask-if" and progress.get(step[1], "").startswith(ON_TOP[0]) != step[2]:
            continue        # does not apply to what the tester saw: say nothing
        print("[%d/%d %s] " % (number, len(steps), datetime.now().strftime("%H:%M")), end="")
        if kind == "do":
            print("YOU: %s" % step[1])
            input("       Press Enter when done. ")
        elif kind == "ask":
            choices = step[2] if len(step) > 2 else YES_NO
            answer = ask(step[1], choices)
            answers.append("%s\n  -> %s" % (step[1], answer))
            if len(step) > 3:
                progress[step[3]] = answer
        elif kind == "headset":
            wanted = step[1]
            need = "a headset connected" if wanted else "no headset connected"
            if headset_connected(phone) == wanted:
                print("script: this case needs %s. The phone agrees. Nothing to do." % need)
            else:
                print("YOU: This case needs %s. %s" % (
                    need,
                    "Connect the Bluetooth headset and leave it on the table, connected."
                    if wanted else "Disconnect every headset."))
                input("       Press Enter when done. ")
                if headset_connected(phone) != wanted:
                    print("       The phone still reports '%s'. The script goes on; if that"
                          % parse_alarm_output(phone.dumpsys_audio()))
                    print("       line is wrong, tell whoever maintains the script.")
            answers.append("headset: needed %s, phone reports '%s'"
                           % (need, parse_alarm_output(phone.dumpsys_audio())))
        elif kind == "phoneapp":
            lines = phone.phone_app_lines()
            answers.append("\n".join(lines))
            print("script: this is what the script reads about the phone's default PHONE APP")
            print("        (the app that shows incoming calls, not KeepAlive):")
            print("\n".join("          " + line for line in lines))
            if phone.default_dialer():
                print("        The first name is the app's internal name. The phone shows the app under")
                print("        its own name, for example 'Phone'.")
            print("YOU: Read three things off the phone, all for the PHONE APP. Do NOT change any")
            print("       switch yet: this step only records how the phone is set up now.")
            print("       a) Its name and version: Settings > Apps > Default apps > Phone app shows")
            print("          the name. Then Settings > Apps > that app; the version is at the bottom.")
            print("       b) Is its switch ON or OFF under Settings > Apps > Special app access >")
            print("          Full-screen notifications?")
            print("       c) Is its switch ON or OFF under Settings > Apps > that app > Notifications?")
            print("       The next three questions ask for a), b) and c).")
        elif kind == "phoneapp-after":
            # the time of Android's last refusal shows whether this call was refused
            lines = phone.phone_app_lines()
            print("script: after this call the phone says:")
            print("\n".join("          " + line for line in lines))
            answers.append("after the call:\n" + "\n".join(lines))
        elif kind == "ask-if":
            on_call_screen = progress.get(step[1], "").startswith(ON_TOP[0])
            if on_call_screen == step[2]:
                answers.append("%s\n  -> %s" % (step[3], ask(step[3], step[4])))
        elif kind == "require":
            answer = ask(step[1], step[2])
            answers.append("%s\n  -> %s" % (step[1], answer))
            # only the one answer that rules the case out stops it. anything else,
            #  the tester's own words included, is recorded and the case goes on
            if answer.startswith(step[3]):
                raise Failure(step[4])
        elif kind == "answer":
            wait_until_answered(phone, progress)
        elif kind == "overlay":
            switch_overlay(phone, step[1], answers, progress)
        elif kind == "fsi":
            switch_full_screen(phone, step[1] == "on", answers, progress)
        elif kind == "set":
            what, value = step[1], step[2]
            if value == "restore":
                value = progress.get("initial " + what)
                if value is None:
                    continue
            print("script: set %s %s" % (what, value))
            worked, notes = cmd_set(phone, argparse.Namespace(what=what, value=value))
            answers.append("%s: wanted %s, %s" % (what, value, "set" if worked else "NOT taken: " + "; ".join(notes)))
            if not worked and step[2] != "restore":
                raise Failure(
                    "the script cannot set %s on this phone, and this case depends on it.\n"
                    "       Run 'selftest' and send its output to whoever maintains the script." % what
                )
        elif kind == "lock":
            print("script: lock the phone (the screen goes dark)")
            cmd_lock(phone, args)
        elif kind == "pause":
            print("script: wait %d minutes. Nothing to do." % step[1])
            pause(step[1], step[2])
        elif kind == "wait":
            print("script: wait for the pre-warning. Nothing to do for about 10 minutes:")
            print("        leave the phone locked and do not touch it.")
            if phone.prompt_state() != PROMPT_NONE:
                print("        A pre-warning is still up from before. It has to go first.")
                wait_until_answered(phone, progress)
            require_monitoring(phone)
            for attempt in range(3):
                try:
                    cmd_wait_prompt(phone, argparse.Namespace(minutes=30))
                except Failure:
                    answers.append(no_prompt_report(phone, directory))
                    raise
                since = time.monotonic() - progress.get("answered_at", -1e9)
                # after two rounds the script takes the pre-warning as it is: it may be
                #  misreading the phone, and must not hold the tester in a loop
                if since >= EARLIEST_NEW_PROMPT_S or attempt == 2:
                    break
                print("        This one came %s after the last was answered. That is too soon for a new"
                      % minutes_seconds(since))
                print("        pre-warning: it is the old one coming back.")
                answers.append("an old pre-warning came back %s after it was answered"
                               % minutes_seconds(since))
                wait_until_answered(phone, progress)
        elif kind == "record":
            print("script: record for %d s" % step[1])
            record_into(phone, argparse.Namespace(id=args.id, seconds=step[1]), directory)
        elif kind == "poke":
            print("script: poke %s" % step[1])
            cmd_poke(phone, argparse.Namespace(what=step[1]))
        elif kind == "show":
            audio = phone.dumpsys_audio()
            lines = [
                "prompt: %s; alarm service: %s" % (phone.prompt_state(), phone.alarm_service()),
                "alarm %s; media %s" % (phone.stream_volume(STREAM_ALARM), phone.stream_volume(STREAM_MUSIC)),
                "alarm output: %s" % parse_alarm_output(audio),
                # what each output gets, which the ear cannot tell apart reliably
                "steps per output, alarm stream: %s" % (parse_stream_levels(audio, "STREAM_ALARM") or "not listed"),
                "steps per output, media stream: %s" % (parse_stream_levels(audio, "STREAM_MUSIC") or "not listed"),
            ]
            print("script: " + "\n        ".join(lines))
            answers.append("the phone reports: " + " | ".join(lines))
        elif kind == "levels":
            audio = phone.dumpsys_audio()
            line = "steps per output: alarm stream [%s], media stream [%s]" % (
                parse_stream_levels(audio, "STREAM_ALARM") or "not listed",
                parse_stream_levels(audio, "STREAM_MUSIC") or "not listed")
            print("script: " + line)
            answers.append(line)
        elif kind == "snapshot":
            print("script: save the dumps")
            save_dumps(phone, directory)
        print()



# ---- main ----------------------------------------------------------------------------


def build_parser():
    parser = argparse.ArgumentParser(
        description="Helper for the hardware cases in docs/release-checklist.md."
    )
    parser.add_argument("-s", "--serial", help="adb serial, when more than one device is connected")
    parser.add_argument(
        "-p", "--package", help="app package; found automatically when one KeepAlive build is installed"
    )
    parser.add_argument("-o", "--out", default="hw-results", help="where results go (default hw-results)")
    commands = parser.add_subparsers(dest="command", metavar="COMMAND")
    commands.required = True

    commands.add_parser("doctor", help="check the phone, the app and its permissions").set_defaults(
        run=cmd_doctor
    )
    commands.add_parser(
        "state", help="print ringer mode, Do Not Disturb, alarm volume, outputs, lock, call and prompt"
    ).set_defaults(run=cmd_state)

    set_ = commands.add_parser(
        "set",
        help="ringer normal|vibrate|silent, dnd off|priority|alarms|none, alarm-volume N, media-volume N, airplane on|off",
    )
    set_.add_argument("what", choices=("ringer", "dnd", "alarm-volume", "media-volume", "airplane"))
    set_.add_argument("value")
    set_.set_defaults(run=cmd_set)

    commands.add_parser("lock", help="turn the screen off (locks the phone)").set_defaults(run=cmd_lock)

    wait = commands.add_parser("wait-prompt", help="wait until the prompt is posted")
    wait.add_argument("minutes", nargs="?", type=int, default=30)
    wait.set_defaults(run=cmd_wait_prompt)

    poke = commands.add_parser(
        "poke", help="volume (STP-01), shade (STP-02) or notification (SND-05)"
    )
    poke.add_argument("what", choices=("volume", "shade", "notification"))
    poke.set_defaults(run=cmd_poke)

    record = commands.add_parser(
        "record", help="sample the prompt and the alarm once a second and save everything"
    )
    record.add_argument("id", help="case ID, for example SND-04")
    record.add_argument("seconds", nargs="?", type=int, default=60)
    record.set_defaults(run=cmd_record)

    commands.add_parser(
        "prepare", help="grant the app everything the cases need (not for the SETUP case)"
    ).set_defaults(run=cmd_prepare)
    commands.add_parser(
        "selftest", help="try every control the script uses and say which ones work on this phone"
    ).set_defaults(run=cmd_selftest)
    battery = commands.add_parser(
        "battery", help="'battery default' puts the app's battery setting back to Android's default"
    )
    battery.add_argument("what", choices=("default",))
    battery.set_defaults(run=cmd_battery)
    commands.add_parser("cases", help="list the guided test cases").set_defaults(run=cmd_cases)

    run = commands.add_parser(
        "run", help="walk through a case step by step: the script says what to do and asks what you saw"
    )
    run.add_argument("id", help="case ID from 'cases', for example SND-04-silent")
    run.set_defaults(run=cmd_run)

    snapshot = commands.add_parser("snapshot", help="save one dump of everything, without sampling")
    snapshot.add_argument("id", help="case ID, for example CON-02")
    snapshot.set_defaults(run=cmd_snapshot)
    return parser


def keep_computer_awake():
    """Stop the computer from going to sleep while a test waits. Returns an undo function.

    Sleep would cut the connection to the phone in the middle of a run. Only the
    automatic sleep is held off; the screen may still turn off, and closing the lid
    or pressing the power button still puts the computer to sleep.
    """
    try:
        if sys.platform == "win32":
            import ctypes

            continuous, system_required = 0x80000000, 0x00000001
            ctypes.windll.kernel32.SetThreadExecutionState(continuous | system_required)
            return lambda: ctypes.windll.kernel32.SetThreadExecutionState(continuous)
        if sys.platform == "darwin":
            command = ["caffeinate", "-i", "-w", str(os.getpid())]
        elif shutil.which("systemd-inhibit"):
            command = ["systemd-inhibit", "--what=sleep:idle", "--why=KeepAlive hardware test",
                       "sleep", "infinity"]
        else:
            return None
        helper = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return helper.terminate
    except Exception:
        return None


LONG_COMMANDS = ("run", "wait-prompt", "record")


def main(argv=None):
    args = build_parser().parse_args(argv)
    wake = None
    try:
        phone = Phone(args.serial, args.package)
        if args.command in LONG_COMMANDS:
            wake = keep_computer_awake()
            if wake:
                print("The computer is kept from going to sleep until this is done.")
            else:
                print("Note: this script could not stop the computer from going to sleep.")
                print("      Turn sleep off in its power settings for the time of the test.")
        args.run(phone, args)
    except Failure as failure:
        print("error: %s" % failure, file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        print("\nstopped")
        return 130
    finally:
        if wake:
            wake()
    return 0


if __name__ == "__main__":
    sys.exit(main())
