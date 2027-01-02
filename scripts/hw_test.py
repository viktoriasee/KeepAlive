#!/usr/bin/env python3
"""Measuring helper for the hardware tests in docs/release-checklist.md.

The checklist says what to do and what to expect. This script does the part a person
cannot: it reads what Android reports (ringer mode, volumes and the volume step of
each output, the alarm's outputs and players, the pre-warning, the phone app and its
permissions, the SIM), sets what can be set over adb and checks that the phone took
it, and saves it all next to your notes.

It does not guide through the cases and does not judge them. An earlier version did;
it is kept on the branch hw-test-guided.

It cannot start a pre-warning: the app's receivers are not exported, so a
pre-warning has to come from a real check period. It does not listen either.

Needs a current Python 3 and adb on the PATH, nothing else. Runs on Windows, Linux and
macOS, no root. Release builds strip their logcat output, so everything here reads
dumpsys; the logcat excerpt is only useful on debug builds.

    python scripts/hw_test.py [-s SERIAL] [-p PACKAGE] [-o DIR] COMMAND [ARGS]

Start with "watch" and leave it running while you test: it checks the phone, says what
is missing, and then keeps a timeline of every change the phone reports and of the
notes you type. Run "selftest" once per phone and Android version: the adb commands
differ between versions and fail quietly.
"""


import argparse
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

# the day this script last changed what it reads or how; it goes into every record
SCRIPT_VERSION = "2027-01-01"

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


def parse_audio_outputs(dumpsys_audio):
    """Every output device any stream is routed to, as "bt_a2dp, hearing_aid, speaker".

    A hearing aid or an LE Audio device shows up here under its own name when it is
    connected, whichever stream Android gives it.
    """
    names = set()
    for line in dumpsys_audio.splitlines():
        if line.strip().startswith("Devices:"):
            names.update(re.findall(r"([A-Za-z_][A-Za-z0-9_]*)\(", line))
    return ", ".join(sorted(names)) or "not listed"


def current_service_states(telephony_registry):
    """The service state of each SIM slot as it is now, e.g. ["1(OUT_OF_SERVICE)", "0(IN_SERVICE)"].

    The dump names "mVoiceRegState" once per slot, on a line that starts with
    "mServiceState=", and then dozens of times more in its history of past changes.
    Only the lines per slot count. Where those cannot be told apart (a fixture, or the
    recorder's log, keep the states alone), the first one per "mCallState" is taken:
    the dump prints one call state per slot and the slots come before the history.
    """
    per_slot = []
    for line in telephony_registry.splitlines():
        if line.strip().startswith("mServiceState="):
            match = re.search(r"mVoiceRegState=(\d(?:\(\w*\))?)", line)
            if match:
                per_slot.append(match.group(1))
    if per_slot:
        return per_slot
    found = re.findall(r"mVoiceRegState=(\d(?:\(\w*\))?)", telephony_registry)
    slots = len(re.findall(r"mCallState=\d", telephony_registry))
    return found[:slots] if slots else found


def parse_network(telephony_registry):
    """Whether the phone has mobile service: "in service", "no service", "radio off" or "unknown".

    A phone with two SIM slots reports one state per slot, the empty slot as out of
    service. The phone has service when any slot has.
    """
    found = [state[0] for state in current_service_states(telephony_registry)]
    states = {"0": "in service", "1": "no service", "2": "emergency calls only", "3": "radio off"}
    for state in ("0", "2", "1", "3"):        # the best any slot reports
        if state in found:
            return states[state]
    return "unknown"


def parse_adb_version(adb_version):
    """"1.0.41, platform-tools 35.0.2" from the output of "adb version"."""
    protocol = re.search(r"Android Debug Bridge version (\S+)", adb_version)
    tools = re.search(r"Version (\S+)", adb_version)
    if not protocol:
        return "unknown"
    return protocol.group(1) + (", platform-tools %s" % tools.group(1) if tools else "")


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


def parse_front_window(dumpsys_window):
    """The window that has the focus: what the user would touch first.

    From "mCurrentFocus=Window{1a2b3c u0 org.example/org.example.CallActivity}", the
    last word: an activity, or a system window such as NotificationShade or Bouncer.
    """
    match = re.search(r"mCurrentFocus=Window\{\S+ \S+ ([^}]+)\}", dumpsys_window)
    if not match:
        return "none" if "mCurrentFocus=null" in dumpsys_window else "unknown"
    name = match.group(1).strip()
    # "org.example/org.example.ui.CallActivity" reads better as "org.example/.ui.CallActivity"
    package, _, activity = name.partition("/")
    if activity.startswith(package + "."):
        name = package + "/" + activity[len(package):]
    return name


def parse_app_behind(dumpsys_window):
    """The app whose screen is open when a system window has the focus in its place.

    From "mFocusedApp=ActivityRecord{1a2b u0 org.example/.CallActivity t12}". With a call
    screen open and the unlock prompt in front of it, the window in front is the prompt
    and this is the call screen. "the same" when the app's own window has the focus.
    """
    match = re.search(r"mFocusedApp=ActivityRecord\{\S+ \S+ (\S+)", dumpsys_window)
    if not match:
        return "none" if "mFocusedApp=null" in dumpsys_window else "unknown"
    name = match.group(1).rstrip("}")
    package, _, activity = name.partition("/")
    if activity.startswith(package + "."):
        name = package + "/" + activity[len(package):]
    return "the same" if name == parse_front_window(dumpsys_window) else name


def parse_lock_state(dumpsys_window):
    locked = re.search(
        r"mDreamingLockscreen=true|isKeyguardShowing=true|mShowingLockscreen=true|KeyguardShowing=true",
        dumpsys_window,
    )
    return "locked" if locked else "unlocked"


def parse_call_state(telephony_registry):
    """"no call", "ringing" or "in a call". With two SIM slots, a call on either counts."""
    found = re.findall(r"mCallState=(\d)", telephony_registry)
    for state, name in (("2", "in a call"), ("1", "ringing"), ("0", "no call")):
        if state in found:
            return name
    return "unknown"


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
    if not modes:
        # "No operations." and then "Default mode: allow": nothing was ever set for the
        #  app, and Android's default for this access is to allow it
        return bool(re.search(r"Default mode: allow", appops_get))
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

    def adb_bytes(self, *args):
        command = ["adb"]
        if self.serial:
            command += ["-s", self.serial]
        return subprocess.run(command + list(args), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL).stdout

    def capture_screen(self, directory, name):
        """Save the screen as a picture and as Android's description of what is on it.

        The description (an XML tree with every text and button) can be searched and
        compared; the picture shows what a person saw. Both may show private things:
        a caller's name, a message. Look before passing them on.
        """
        saved = []
        picture = self.adb_bytes("exec-out", "screencap", "-p")
        if picture[:4] == b"\x89PNG":
            (directory / (name + ".png")).write_bytes(picture)
            saved.append(name + ".png")
        self.shell("uiautomator", "dump", "/data/local/tmp/keepalive-hwtest-ui.xml")
        tree = self.shell("cat", "/data/local/tmp/keepalive-hwtest-ui.xml")
        self.shell("rm", "-f", "/data/local/tmp/keepalive-hwtest-ui.xml")
        if tree.lstrip().startswith("<?xml"):
            write(directory / (name + ".xml"), tree)
            saved.append(name + ".xml")
        return saved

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
        windows = self.shell("dumpsys", "window")
        registry = self.shell("dumpsys", "telephony.registry")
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
            "first unlock since restart: %s" % first_unlock(self),
            "window in front: %s" % parse_front_window(windows),
            "  app behind it: %s" % parse_app_behind(windows),
            "call:           %s" % parse_call_state(registry),
            "mobile network: %s (per SIM slot: %s)" % (
                parse_network(registry), ", ".join(current_service_states(registry)) or "not listed"),
            "airplane mode:  %s" % (
                "on" if self.shell("settings", "get", "global", "airplane_mode_on").strip() == "1" else "off"),
            "SIM:            %s" % {
                "ready": "ready",
                "none": "NONE: no alert SMS can be sent and the phone cannot be called (SYS-07)",
                "locked": "LOCKED, it waits for its PIN: no network, no alert SMS (%s)" % self.prop("gsm.sim.state"),
                "unknown": "unknown (%s)" % self.prop("gsm.sim.state"),
            }[parse_sim_state(self.prop("gsm.sim.state"))],
            "SIM lock:       %s" % {
                "on": "ON: after a restart the phone has no network until the PIN is entered",
                "off": "off",
            }.get(sim_lock(self), sim_lock(self)),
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


def parse_pending_alarms(dumpsys_alarm, package, now=None):
    """The times of the alarms the app has waiting, as (datetime or None) per alarm.

    Only entries of the form "Alarm{... package}" count: the same dump also names the
    package in its statistics, long after monitoring was switched off.

    Android gives the time as a date ("origWhen=2026-12-31 18:40:00.000") for an alarm
    on the wall clock, and as a distance from now ("origWhen=+8m39s760ms", or "-5s12ms"
    when it is overdue) for one on the time since boot.
    """
    now = now or datetime.now()
    lines = dumpsys_alarm.splitlines()
    alarms = []
    for index, line in enumerate(lines):
        if not re.match(r"\s*\w+ #\d+: Alarm\{", line) or package not in line:
            continue        # also skips "Next wake from idle: Alarm{...}", which repeats an entry
        when = None
        for follow in lines[index:index + 6]:
            match = re.search(r"origWhen=(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", follow)
            if match:
                when = datetime.strptime(match.group(1), "%Y-%m-%d %H:%M:%S")
                break
            match = re.search(r"origWhen=([+-])((?:\d+[dhms])+)(?:\d+ms)?(?=\s|$)", follow)
            if match:
                units = {"d": 86400, "h": 3600, "m": 60, "s": 1}
                seconds = sum(int(n) * units[u] for n, u in re.findall(r"(\d+)([dhms])", match.group(2)))
                when = now + timedelta(seconds=seconds if match.group(1) == "+" else -seconds)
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
    """Before waiting for a pre-warning: stop when none can come."""
    if not monitoring_seems_on(phone):
        raise Failure(
            "the app has no check scheduled, so no pre-warning can come. Monitoring is off in\n"
            "       KeepAlive (it switches itself off after an alert has gone out): switch it on.\n"
            "       If it clearly is on, this script misreads the phone: pass --anyway."
        )
    due = next_check(phone)
    if due:
        minutes = (due - datetime.now()).total_seconds() / 60
        print("        The app's next check is due at %s." % due.strftime("%H:%M"))
        if minutes > 20:
            raise Failure(
                "the next check is %d minutes away. The check period in KeepAlive is not 0.17 hours:\n"
                "       set it (and the waiting time to 10 minutes) and try again, or pass --anyway." % minutes
            )


def parse_sim_state(gsm_sim_state):
    """'ready', 'locked', 'none' or 'unknown' from the property gsm.sim.state (one entry per slot).

    'locked': a SIM is there but waits for its PIN or PUK, as after every restart when
    the SIM lock is on. Until the PIN is entered the phone has no network.
    """
    states = [s.strip().upper() for s in gsm_sim_state.split(",") if s.strip()]
    if any(s in ("LOADED", "READY") for s in states):
        return "ready"
    if any(s in ("PIN_REQUIRED", "PUK_REQUIRED", "PERM_DISABLED", "NETWORK_LOCKED") for s in states):
        return "locked"
    if states and all(s in ("ABSENT", "NOT_READY", "UNKNOWN", "CARD_IO_ERROR") for s in states):
        return "none"
    return "unknown"


SIM_LOCK_DUMP = ("dumpsys", "activity", "service", "TelephonyDebugService")
SIM_LOCK_LINES = r"mPin1State=PINSTATE_\w+|mIccLockEnabled=\w+"


def parse_sim_lock(dumpsys_phone):
    """Whether a SIM asks for its PIN after a restart: "on", "off", "blocked" or "unknown".

    From the dump of the telephony service (not "dumpsys phone", which leaves the card
    out), which says per SIM application "mPin1State=PINSTATE_..." and
    "mIccLockEnabled=true". The same dump repeats older states as "pin1=..." in its
    history; those do not count. With the lock on, the phone has no network after a restart
    until someone enters the PIN, so no alert SMS can go out in that time.
    """
    pins = re.findall(r"mPin1State=PINSTATE_(\w+)", dumpsys_phone)
    enabled = re.findall(r"mIccLockEnabled=(\w+)", dumpsys_phone)
    if any("BLOCKED" in pin for pin in pins):
        return "blocked"
    if "ENABLED_NOT_VERIFIED" in pins:
        return "on, and the PIN has not been entered"
    if "ENABLED_VERIFIED" in pins or "true" in enabled:
        return "on"
    if "DISABLED" in pins or "false" in enabled:
        return "off"
    return "unknown"


def parse_user_state(dumpsys_user, user="0"):
    """The state Android gives for a user, e.g. "RUNNING_LOCKED", or "" when it is not found.

    From "dumpsys user": the line "State: ..." that follows "UserInfo{0:...".
    """
    match = re.search(r"UserInfo\{%s:.*?State: (\w+)" % re.escape(user), dumpsys_user, re.S)
    return match.group(1) if match else ""


def parse_first_unlock(user_state, ce_available=""):
    """Whether the phone has been unlocked since it was switched on.

    "not yet (before first unlock)": the user's data is still encrypted; apps that are
    not built for that do not run, and the SIM may wait for its PIN.
    "done (after first unlock)": the normal state, also while the screen is locked.
    Falls back on the property sys.user.N.ce_available, which Android sets to "true"
    once the data is unlocked.
    """
    if user_state == "RUNNING_LOCKED":
        return "not yet (before first unlock)"
    if user_state in ("RUNNING_UNLOCKING", "RUNNING_UNLOCKED"):
        return "done (after first unlock)"
    if ce_available.strip() == "true":
        return "done (after first unlock)"
    return "unknown"


def first_unlock(phone):
    user = phone.shell("am", "get-current-user").strip()
    user = user if user.isdigit() else "0"
    return parse_first_unlock(parse_user_state(phone.shell("dumpsys", "user"), user),
                              phone.prop("sys.user.%s.ce_available" % user))


def sim_lock(phone):
    return parse_sim_lock(phone.shell(*SIM_LOCK_DUMP))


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
    print("\nneeded for every case except the setup cases:")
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
        print("  (To test the app's own permission requests, leave everything as it is.)")
    elif battery != "optimised":
        print("  Run 'battery default', so that the app runs under the battery setting a user has.")
    elif not monitoring_seems_on(phone):
        print("  In KeepAlive: add a test SMS contact, set the check period to 0.17 hours and the")
        print("  waiting time to 10 minutes, and switch monitoring on. The script cannot do this.")
    else:
        print("  Nothing. The phone is ready for the checklist.")
    print("\nA line this script could not read shows empty or 'unknown': check it on the phone.")


def cmd_prepare(phone, args):
    """Grant everything the cases need, so that a fresh install can be tested at once."""
    print("Granting what the test cases need. This skips the app's own requests: test those")
    print("first (the setup cases of the checklist) if you want to test them on this install.\n")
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
    audio = phone.dumpsys_audio()
    registry = phone.shell("dumpsys", "telephony.registry")
    results.append(("read: alarm output", parse_alarm_output(audio) != "unknown", []))
    results.append(("read: steps per output", parse_stream_levels(audio, "STREAM_ALARM") != "", []))
    results.append(("read: ringer mode", parse_ringer_mode(audio) != "unknown", []))
    results.append(("read: call state", parse_call_state(registry) != "unknown", []))
    results.append(("read: mobile network", parse_network(registry) != "unknown", []))
    results.append(("read: window in front", parse_front_window(phone.shell("dumpsys", "window")) != "unknown", []))
    with __import__("tempfile").TemporaryDirectory() as scratch:
        results.append(("read: screen", len(phone.capture_screen(Path(scratch), "probe")) == 2,
                        ["a picture and a description of the screen are both needed"]))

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
        print("Not working here: %s. Set those by hand, and do not rely on what the script reports for them." % ", ".join(failed))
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
    if not args.anyway:
        require_monitoring(phone)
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


def environment_lines(phone):
    """What ran the test: needed to repeat it, and to explain a difference."""
    import platform
    return [
        "script:   hw_test.py of %s" % SCRIPT_VERSION,
        "adb:      %s" % parse_adb_version(phone.adb("version")),
        "python:   %s" % platform.python_version(),
        "computer: %s %s" % (platform.system(), platform.release()),
    ]


def save_dumps(phone, directory):
    write(directory / "environment.txt", "\n".join(environment_lines(phone)) + "\n")
    # for hearing aids and other Bluetooth devices: what is paired and connected
    write(directory / "bluetooth.txt", phone.shell("dumpsys", "bluetooth_manager"))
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


def save_app_log(phone, directory):
    """KeepAlive's own debug log. adb can read it from a debug build only."""
    text = phone.shell("run-as", phone.package, "cat", "files/app_debug_logs.txt")
    if text.strip() and "run-as:" not in text and "No such file" not in text:
        write(directory / "keepalive-debug-log.txt", text)
        return True
    return False


def cmd_screen(phone, args):
    directory = result_dir(phone, args)
    saved = phone.capture_screen(directory, "screen-" + datetime.now().strftime("%H%M%S"))
    print("window in front: %s" % parse_front_window(phone.shell("dumpsys", "window")))
    print("saved in %s: %s" % (directory, ", ".join(saved) if saved else "nothing, the phone gave none"))
    print("Look at them before passing them on: they show what was on the screen.")


def cmd_snapshot(phone, args):
    directory = result_dir(phone, args)
    state = "\n".join(phone.state_lines())
    write(directory / "state.txt", state + "\n")
    save_dumps(phone, directory)
    print(state)
    print("saved to %s" % directory)
    if not save_app_log(phone, directory):
        print("KeepAlive's own debug log is not readable from this build: copy it in the app")
        print("(menu > Debug Logs) if you need it. Its times are in UTC.")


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


# ---- the volume grid -----------------------------------------------------------------

HOW_LOUD = ("not at all", "quiet", "medium", "loud")


def ask(question, choices):
    """Put a question to the tester: a number picks an answer, a note may follow it."""
    print(question)
    for number, choice in enumerate(choices, 1):
        print("    %d = %s" % (number, choice))
    while True:
        typed = input("  Type a number (a note may follow it), or your own words: ").strip()
        match = re.match(r"(\d+)\b[ .:,-]*(.*)", typed)
        if typed and not match:
            return typed
        if match and 1 <= int(match.group(1)) <= len(choices):
            note = match.group(2).strip()
            return choices[int(match.group(1)) - 1] + (" (%s)" % note if note else "")
        print("  Please answer with one of the numbers, or in your own words.")


def levels_line(phone):
    audio = phone.dumpsys_audio()
    return "steps per output: alarm stream [%s], media stream [%s]" % (
        parse_stream_levels(audio, "STREAM_ALARM") or "not listed",
        parse_stream_levels(audio, "STREAM_MUSIC") or "not listed")


def cmd_volumes(phone, args):
    """Nine settings of alarm and media volume while an alarm rings.

    Whatever makes the alarm ring is up to the tester: KeepAlive's pre-warning, or a
    clock alarm, which plays on the same alarm channel and needs no waiting. At each
    setting the script records Android's volume step per output and asks how loud the
    headset and the speaker are. The volumes are put back at the end.
    """
    args.id = args.id or "volumes"
    directory = result_dir(phone, args)
    start = {what: volume_number(phone.stream_volume(stream))
             for what, stream in (("alarm-volume", STREAM_ALARM), ("media-volume", STREAM_MUSIC))}
    notes = ["\n".join(phone.state_lines()), ""]
    print("Make an alarm ring: KeepAlive's pre-warning, or a clock alarm set for a minute from now.")
    print("Do not change any volume by hand. The speaker and the headset play the same sound, so")
    print("judge them one after the other; some settings are very loud.")
    notes.append("what rang: " + (input("What is ringing (app and version)? ").strip() or "not said"))
    try:
        for media in ("3", "13", "25"):
            for alarm in ("1", "4", "7"):
                for what, value in (("media-volume", media), ("alarm-volume", alarm)):
                    worked, tried = apply_setting(phone, what, value)
                    if not worked:
                        raise Failure("the phone did not take %s %s: %s. Run 'selftest'."
                                      % (what, value, "; ".join(tried)))
                line = levels_line(phone)
                print("\nalarm %s, media %s. %s" % (alarm, media, line))
                notes.append("alarm %s, media %s: %s" % (alarm, media, line))
                notes.append("  headset: " + ask("How loud is the HEADSET?", HOW_LOUD))
                notes.append("  speaker: " + ask("How loud is the phone's SPEAKER?", HOW_LOUD))
    finally:
        for what, stream in (("alarm-volume", STREAM_ALARM), ("media-volume", STREAM_MUSIC)):
            if start[what] is not None:
                set_volume(phone, stream, start[what])
        notes.append("volumes put back to alarm %s, media %s" % (start["alarm-volume"], start["media-volume"]))
        write(directory / "volumes.txt", "\n".join(notes) + "\n")
        print("\nVolumes put back. Saved to %s" % (directory / "volumes.txt"))


# ---- fixtures ------------------------------------------------------------------------
#
# Android's answers are not a documented format and change between versions. To keep
# this script right with little effort, the answers of a real phone are kept as files
# and every reader is tested against them (scripts/tests). When a new Android version
# breaks a reader, the test names it, and it can be fixed without the phone at hand.
#
# A fixture keeps only the lines the readers use, with addresses removed, and what the
# readers made of them, which the person who took it checks against the phone.

FIXTURE_DIR = Path(__file__).resolve().parent / "tests" / "fixtures"
APP_OPS = ("GET_USAGE_STATS", "SCHEDULE_EXACT_ALARM", "SYSTEM_ALERT_WINDOW", "RUN_ANY_IN_BACKGROUND")
MAC = re.compile(r"\b[0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5}\b")


def keep_lines(text, pattern, limit=220):
    chosen = [line.rstrip()[:limit] for line in text.splitlines() if re.search(pattern, line)]
    return MAC.sub("XX:XX:XX:XX:XX:XX", "\n".join(chosen))


def collect_raw(phone):
    """The phone's answers, cut down to the lines the readers use."""
    package, uid, dialer = phone.package, phone.uid(), phone.default_dialer()
    registry = phone.shell("dumpsys", "telephony.registry")
    service_states = ["mVoiceRegState=" + state for state in current_service_states(registry)]
    alarm_lines, keep = [], 0
    for line in phone.shell("dumpsys", "alarm").splitlines():
        if re.match(r"\s*\w+ #\d+: Alarm\{", line) and package in line:
            keep = 6
        if keep:
            if "Alarm{" in line or "origWhen" in line:
                alarm_lines.append(line.rstrip()[:220])
            keep -= 1
    raw = {
        "dumpsys audio": keep_lines(
            phone.dumpsys_audio(),
            r"^\s*- STREAM_|^\s*Current:|^\s*Devices:|mode \(internal\)|Ringer mode|u/pid: ?%s/" % uid),
        "dumpsys telephony.registry": "\n".join(
            re.findall(r"mCallState=\d", registry) + service_states),
        "dumpsys window": keep_lines(
            phone.shell("dumpsys", "window"),
            r"mCurrentFocus=|mFocusedApp=|mDreamingLockscreen=|isKeyguardShowing=|mShowingLockscreen=|KeyguardShowing="),
        "dumpsys notification": keep_lines(
            phone.dumpsys_notification(), r"NotificationRecord.*pkg=%s " % re.escape(package)),
        "dumpsys activity services": keep_lines(phone.dumpsys_services(), r"ServiceRecord"),
        "dumpsys alarm": "\n".join(alarm_lines),
        "dumpsys package": keep_lines(
            phone.shell("dumpsys", "package", package),
            r"versionName=|android\.permission\.(SEND_SMS|POST_NOTIFICATIONS|READ_PHONE_STATE|CALL_PHONE): granted"),
        "deviceidle whitelist has the app": str(package in phone.shell("dumpsys", "deviceidle", "whitelist")),
        "volume alarm": phone.shell("cmd", "media_session", "volume", "--stream", STREAM_ALARM, "--get").strip(),
        "volume media": phone.shell("cmd", "media_session", "volume", "--stream", STREAM_MUSIC, "--get").strip(),
        "zen_mode": phone.shell("settings", "get", "global", "zen_mode").strip(),
        "airplane_mode_on": phone.shell("settings", "get", "global", "airplane_mode_on").strip(),
        "gsm.sim.state": phone.prop("gsm.sim.state"),
        # the states alone: the lines around them hold the card's numbers
        "telephony service, SIM lock": "\n".join(re.findall(SIM_LOCK_LINES, phone.shell(*SIM_LOCK_DUMP))),
        # the state alone: the lines around it hold the names of the phone's users
        "user state": parse_user_state(phone.shell("dumpsys", "user")),
        "ce_available": phone.prop("sys.user.0.ce_available"),
        "default dialer": dialer,
    }
    for op in APP_OPS:
        raw["appops app " + op] = phone.shell("cmd", "appops", "get", package, op).strip()
    if dialer:
        raw["appops dialer USE_FULL_SCREEN_INTENT"] = phone.shell(
            "cmd", "appops", "get", dialer, "USE_FULL_SCREEN_INTENT").strip()
    return raw, package, uid


def readings_from_raw(raw, package, uid):
    """What the readers make of a set of answers. The tests call this on every fixture."""
    audio, windows = raw["dumpsys audio"], raw["dumpsys window"]
    players = parse_alarm_players(audio, uid)
    pending = parse_pending_alarms(raw["dumpsys alarm"], package)
    volume = lambda text: volume_number(text[text.lower().index("volume is"):]) if "volume is" in text.lower() else None
    readings = {
        "ringer mode": parse_ringer_mode(audio),
        "do not disturb": parse_dnd_mode(raw["zen_mode"]),
        "alarm output": parse_alarm_output(audio),
        "audio outputs in use": parse_audio_outputs(audio),
        "alarm steps per output": parse_stream_levels(audio, "STREAM_ALARM"),
        "media steps per output": parse_stream_levels(audio, "STREAM_MUSIC"),
        "app's alarm players": len(players),
        "screen": parse_lock_state(windows),
        "window in front": parse_front_window(windows),
        "app behind it": parse_app_behind(windows),
        "call": parse_call_state(raw["dumpsys telephony.registry"]),
        "mobile network": parse_network(raw["dumpsys telephony.registry"]),
        "pre-warning": parse_prompt_state(raw["dumpsys notification"], package),
        "alarm service": parse_alarm_service(raw["dumpsys activity services"]),
        "checks scheduled": len(pending),
        "SIM": parse_sim_state(raw["gsm.sim.state"]),
        "airplane mode": "on" if raw["airplane_mode_on"] == "1" else "off",
        "alarm volume": volume(raw["volume alarm"]),
        "media volume": volume(raw["volume media"]),
        "SMS permission": parse_permission(raw["dumpsys package"], "SEND_SMS"),
    }
    if "telephony service, SIM lock" in raw:      # fixtures taken before the script read it have none
        readings["SIM lock"] = parse_sim_lock(raw["telephony service, SIM lock"])
    if "user state" in raw:
        readings["first unlock"] = parse_first_unlock(raw["user state"], raw.get("ce_available", ""))
    for op in APP_OPS:
        readings["app may " + op] = appop_allowed(raw["appops app " + op], op)
    if "appops dialer USE_FULL_SCREEN_INTENT" in raw:
        readings["phone app full-screen"] = describe_full_screen(
            raw["appops dialer USE_FULL_SCREEN_INTENT"]).split(";")[0]
    return readings


def cmd_fixture(phone, args):
    """Keep this phone's answers as a test fixture, in the state the phone is in now."""
    import json
    raw, package, uid = collect_raw(phone)
    fixture = {
        "meta": {
            "phone": phone.prop("ro.product.model"),
            "android": phone.prop("ro.build.version.release"),
            "api": phone.prop("ro.build.version.sdk"),
            "build": phone.prop("ro.build.display.id"),
            "taken": datetime.now().strftime("%Y-%m-%d"),
            "script": SCRIPT_VERSION,
            "adb": parse_adb_version(phone.adb("version")),
            "state": args.label,
            "package": package,
            "uid": uid,
        },
        "raw": raw,
        "expected": readings_from_raw(raw, package, uid),
    }
    name = "%s-android%s-%s.json" % (
        re.sub(r"[^A-Za-z0-9]+", "", fixture["meta"]["phone"]).lower(), fixture["meta"]["android"],
        re.sub(r"[^A-Za-z0-9]+", "-", args.label).strip("-").lower())
    FIXTURE_DIR.mkdir(parents=True, exist_ok=True)
    path = FIXTURE_DIR / name
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(fixture, indent=2, ensure_ascii=False) + "\n")
    print("This is what the script reads from the phone right now:\n")
    for key, value in fixture["expected"].items():
        flag = "   <-- the script cannot read this" if value in ("unknown", "", "not listed", None) else ""
        print("  %-26s %s%s" % (key + ":", value, flag))
    print("\nSaved as %s" % path)
    print("Compare each line with the phone. If one is wrong, do NOT commit the file: send it to")
    print("whoever maintains the script instead. If all are right, commit it: from then on the tests")
    print("make sure the script keeps reading this phone correctly.")
    print("The file holds only the lines the script uses, with addresses removed. Read it once")
    print("before you publish it.")


# ---- watching along ------------------------------------------------------------------
#
# The tester works through the checklist freely. This keeps a record next to it: every
# change the phone reports, with its time, and whatever the tester types. It asks
# nothing and prescribes nothing, and it depends only on Android, not on the app's
# texts. Much of what goes wrong in a sound or call test cannot be seen or heard: a
# volume that was never set, a notification Android refused, a player that restarted.

WATCH_EVERY_S = 2


def age_seconds(text, key):
    """The age in seconds of "key=+1h2m3s456ms ago" in an appops answer, or None."""
    match = re.search(r"%s=\+([0-9dhms]+?)(?:\d+ms)? ago" % key, text)
    if not match:
        return None
    units = {"d": 86400, "h": 3600, "m": 60, "s": 1}
    return sum(int(n) * units[u] for n, u in re.findall(r"(\d+)([dhms])", match.group(1)))


def watch_reading(phone, uid, slow):
    """What is compared from one look at the phone to the next."""
    audio = phone.dumpsys_audio()
    players = parse_alarm_players(audio, uid)
    registry = phone.shell("dumpsys", "telephony.registry")
    windows = phone.shell("dumpsys", "window")
    reading = {
        "call": parse_call_state(registry),
        "mobile network": parse_network(registry),
        "ringer mode": parse_ringer_mode(audio),
        "do not disturb": parse_dnd_mode(phone.shell("settings", "get", "global", "zen_mode")),
        "alarm output": parse_alarm_output(audio).replace("Devices: ", ""),
        "audio outputs in use": parse_audio_outputs(audio),
        "alarm steps per output": parse_stream_levels(audio, "STREAM_ALARM") or "not listed",
        "media steps per output": parse_stream_levels(audio, "STREAM_MUSIC") or "not listed",
        "screen": parse_lock_state(windows),
        "window in front": parse_front_window(windows),
        "app behind it": parse_app_behind(windows),
        "airplane mode": (
            "on" if phone.shell("settings", "get", "global", "airplane_mode_on").strip() == "1" else "off"),
        "pre-warning": phone.prompt_state(),
        "alarm service": phone.alarm_service(),
        "app's alarm players": "%d playing%s" % (
            sum(1 for line in players if "state:started" in line),
            (", ids " + " ".join(sorted(set(re.findall(r"piid:\d+", " ".join(players))))))
            if players else ""),
    }
    if reading["alarm steps per output"] == "not listed":
        # a phone whose audio dump this script cannot read: the plain volumes at least
        reading["alarm volume"] = phone.stream_volume(STREAM_ALARM)
        reading["media volume"] = phone.stream_volume(STREAM_MUSIC)
    if slow:
        # these cost more adb calls and change rarely
        reading["SIM"] = sim_state(phone)
        reading["SIM lock"] = sim_lock(phone)
        reading["first unlock"] = first_unlock(phone)
        due = next_check(phone)
        reading["next check"] = due.strftime("%H:%M") if due else (
            "scheduled" if monitoring_seems_on(phone) else "NONE scheduled: monitoring is off")
        reading["battery setting"] = battery_setting(phone)
    return reading


# what a change usually means, said once next to the change. Android's behaviour only
HINTS = {
    ("pre-warning", PROMPT_FALLBACK):
        "the app does not play the alarm itself; the notification makes the sound (quieter, and silent in silent mode)",
    ("alarm service", "not running"): "the app's alarm has stopped",
    ("call", "ringing"): "note what is on top of the screen now",
    ("screen", "unlocked"): "an unlock answers a pre-warning, unless apps to monitor are selected",
}


# While the cable is off (a blockout bag, a walk to a place without reception) the
#  computer cannot ask the phone anything. So a small recorder runs on the phone itself
#  for the whole session and writes the few things that matter then to a file, which is
#  read back when the phone answers again. It needs nothing installed: a shell loop.
RECORDER_SCRIPT = "/data/local/tmp/keepalive-hwtest.sh"
RECORDER_LOG = "/data/local/tmp/keepalive-hwtest.log"
RECORDER_EVERY_S = 5


def start_recorder(phone, uid):
    import tempfile
    script = """#!/system/bin/sh
# written by hw_test.py; safe to delete
while true; do
  echo "@@ $(date +%%s)"
  dumpsys telephony.registry | grep -E "^ *(mCallState=|mServiceState=)" | grep -oE "mCallState=[0-9]|mVoiceRegState=[0-9]"
  dumpsys notification --noredact | grep -E "NotificationRecord.*pkg=%(pkg)s " | cut -c1-240
  echo "svc=$(dumpsys activity services %(pkg)s | grep -c %(service)s)"
  echo "air=$(settings get global airplane_mode_on)"
  dumpsys audio | grep -E "mode \\(internal\\)|u/pid: ?%(uid)s/" | cut -c1-240
  sleep %(every)d
done
""" % {"pkg": phone.package, "service": ALARM_SERVICE, "uid": uid, "every": RECORDER_EVERY_S}
    stop_recorder(phone)
    with tempfile.NamedTemporaryFile("w", suffix=".sh", delete=False, newline="\n") as handle:
        handle.write(script)
    try:
        phone.adb("push", handle.name, RECORDER_SCRIPT)
    finally:
        os.unlink(handle.name)
    phone.shell("rm -f %s; nohup sh %s > %s 2>/dev/null &" % (RECORDER_LOG, RECORDER_SCRIPT, RECORDER_LOG))
    time.sleep(1.5)
    return "@@" in phone.shell("head", "-n", "1", RECORDER_LOG)


def stop_recorder(phone):
    phone.shell("pkill -f keepalive-hwtest.sh; rm -f %s %s" % (RECORDER_SCRIPT, RECORDER_LOG))


def parse_recorder(text, package, uid):
    """The recorder's file as [(unix time, reading)], with the keys watch_reading uses."""
    entries = []
    for block in text.split("@@ ")[1:]:
        first, _, rest = block.partition("\n")
        if not first.strip().isdigit():
            continue
        players = parse_alarm_players(rest, uid)
        service = re.search(r"svc=(\d+)", rest)
        airplane = re.search(r"air=(\d)", rest)
        reading = {
            "call": parse_call_state(rest),
            "mobile network": parse_network(rest),
            "pre-warning": parse_prompt_state(rest, package),
            "alarm service": "running" if service and service.group(1) != "0" else "not running",
            "ringer mode": parse_ringer_mode(rest),
            "airplane mode": "on" if airplane and airplane.group(1) == "1" else "off",
            "app's alarm players": "%d playing%s" % (
                sum(1 for line in players if "state:started" in line),
                (", ids " + " ".join(sorted(set(re.findall(r"piid:\d+", " ".join(players))))))
                if players else ""),
        }
        entries.append((int(first.strip()), reading))
    return entries


def cmd_watch(phone, args):
    """Run along with a test session and keep a timeline of what the phone reports."""
    directory = result_dir(phone, argparse.Namespace(out=args.out, id=args.id or "session-" + datetime.now().strftime("%H%M")))
    log_path = directory / "timeline.txt"
    uid = phone.uid()

    def log(text, show=True):
        line = "%s  %s" % (clock(), text)
        with open(log_path, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")
        if show:
            print(line)

    # the start: is this phone usable at all, and is the app ready
    print("Checking the phone first.\n")
    state = "\n".join(phone.state_lines())
    write(directory / "state-at-start.txt", state + "\n")
    print(state)
    problems = []
    for what, stream in (("alarm-volume", STREAM_ALARM), ("media-volume", STREAM_MUSIC)):
        if volume_number(phone.stream_volume(stream)) is None:
            problems.append("cannot read the %s on this phone: run 'selftest'" % what)
    if parse_stream_levels(phone.dumpsys_audio(), "STREAM_ALARM") == "":
        problems.append("cannot read the volume step per output on this phone: loudness will not be in the timeline")
    missing = missing_requirements(phone)
    if missing:
        problems.append("the app lacks: %s. Run 'prepare', unless you are testing the app's own requests"
                        % ", ".join(entry[0] for entry in missing))
    if battery_setting(phone) != "optimised":
        problems.append("battery setting is %s, not Android's default: run 'battery default'" % battery_setting(phone))
    if not monitoring_seems_on(phone):
        problems.append("no check is scheduled: switch monitoring on in KeepAlive, or no pre-warning will come")
    if sim_state(phone) == "none":
        problems.append("no usable SIM: no alert SMS can go out and the phone cannot be called")
    if sim_state(phone) == "locked":
        problems.append("the SIM waits for its PIN: no network, so no alert SMS can go out")
    if sim_lock(phone).startswith("on"):
        print("Note: the SIM lock is on. After a restart the phone has no network until the PIN is entered.")
    print()
    if problems:
        print("Before you test:")
        for problem in problems:
            print("  - " + problem)
    else:
        print("The phone is ready.")
    for problem in problems:
        log("AT START: " + problem, show=False)

    print("\nWatching. There is nothing to do in this window: leave it open and work through the")
    print("checklist. A line appears below whenever the phone reports a change.")
    print("If you like, type a note and press Enter at any time, for example the ID of the case")
    print("you are starting ('SND-04 start') or what you see and hear. Ctrl+C ends it.\n")
    log("watching %s on %s, Android %s" % (phone.package, phone.prop("ro.product.model"),
                                            phone.prop("ro.build.version.release")))
    for line in environment_lines(phone):
        log(line, show=False)
    recorder = start_recorder(phone, uid)
    log("recorder on the phone: %s" % (
        "running; it bridges the time without a cable" if recorder
        else "NOT running on this phone; time without a cable will be a gap"), show=not recorder)

    # notes are read on a thread, so that watching goes on while nothing is typed
    import queue
    import threading
    notes = queue.Queue()

    def read_notes():
        while True:
            try:
                notes.put(input())
            except (EOFError, KeyboardInterrupt):
                return

    threading.Thread(target=read_notes, daemon=True).start()

    dialer = phone.default_dialer()
    last = {}
    last_refused = last_allowed = 0.0
    last_picture = 0.0
    looks = 0
    lost_at = None

    def replay_gap(since, until):
        """Put what the phone recorded by itself into the timeline, for the time without a cable."""
        entries = [(at, r) for at, r in parse_recorder(phone.shell("cat", RECORDER_LOG), phone.package, uid)
                   if since - RECORDER_EVERY_S <= at <= until]
        if not entries:
            log("the phone recorded nothing for the time without a cable: that time is a gap")
            return
        shown = 0
        for at, recorded in entries:
            stamp = datetime.fromtimestamp(at).strftime("%H:%M:%S")
            for key, value in recorded.items():
                if value == "unknown":
                    continue        # the recorder caught no line for it this time
                if key in last and last[key] != value:
                    line = "%s  (recorded on the phone) %s: %s  ->  %s" % (stamp, key, last[key], value)
                    with open(log_path, "a", encoding="utf-8") as handle:
                        handle.write(line + "\n")
                    print(line)
                    shown += 1
                last[key] = value
        log("from the phone's own record of that time: %d looks, %d changes" % (len(entries), shown))

    try:
        while True:
            began = time.monotonic()
            while not notes.empty():
                note = notes.get().strip()
                if note:
                    log("NOTE: " + note, show=False)
            if phone.adb("get-state").strip() != "device":
                if lost_at is None:
                    lost_at = time.time()
                    log("CONNECTION LOST: the phone does not answer (cable off, or in a bag). "
                        "Notes still go into the timeline")
                    print("          The phone keeps its own record meanwhile. To reconnect WITHOUT unlocking,")
                    print("          the phone must accept USB while locked: on GrapheneOS set the USB-C port")
                    print("          to 'On' (Settings > Security > Exploit protection) before the test.")
                time.sleep(WATCH_EVERY_S)
                continue
            if lost_at is not None:
                log("connection back after %s" % minutes_seconds(time.time() - lost_at))
                replay_gap(lost_at, time.time())
                lost_at = None
            reading = watch_reading(phone, uid, slow=looks % 8 == 0)
            if phone.adb("get-state").strip() != "device":
                continue        # the cable came out during this look: next round reports the loss
            worth_a_picture = False
            for key, value in reading.items():
                if key not in last:
                    log("%s: %s" % (key, value), show=looks > 0)
                elif last[key] != value:
                    hint = HINTS.get((key, value))
                    log("%s: %s  ->  %s%s" % (key, last[key], value, "   (%s)" % hint if hint else ""))
                    # what is on the screen when a pre-warning or a call comes, goes, or is
                    #  covered: the moments a person describes worst
                    busy = reading["pre-warning"] != PROMPT_NONE or reading["call"] != "no call"
                    if key in ("pre-warning", "call") or (key in ("window in front", "app behind it") and busy):
                        worth_a_picture = True
                last[key] = value
            if worth_a_picture and not args.no_screens and time.monotonic() - last_picture > 3:
                last_picture = time.monotonic()
                saved = phone.capture_screen(directory, "screen-" + datetime.now().strftime("%H%M%S"))
                log("screen saved: %s" % (", ".join(saved) if saved else "FAILED, the phone gave none"))
            # what Android did with the phone app's full-screen notification, which is how
            #  an incoming call gets to the front of a locked phone
            if dialer and reading["call"] != "no call":
                answer = phone.shell("cmd", "appops", "get", dialer, "USE_FULL_SCREEN_INTENT")
                refused, allowed = age_seconds(answer, "rejectTime"), age_seconds(answer, "time")
                now = time.time()
                if refused is not None and refused < 20 and now - last_refused > 30:
                    log("phone app %s: Android REFUSED its full-screen notification" % dialer)
                    last_refused = now
                if allowed is not None and allowed < 20 and now - last_allowed > 30:
                    log("phone app %s: Android allowed its full-screen notification" % dialer)
                    last_allowed = now
            if looks == 0:
                print("%s  first readings taken (they are in the timeline). Waiting for changes ..." % clock())
            looks += 1
            time.sleep(max(0.2, WATCH_EVERY_S - (time.monotonic() - began)))
    except KeyboardInterrupt:
        pass
    finally:
        log("stopped watching", show=False)
        try:
            recorded = phone.shell("cat", RECORDER_LOG)
            if "@@" in recorded:
                write(directory / "recorded-on-the-phone.txt", recorded)
            stop_recorder(phone)
            save_dumps(phone, directory)
            save_app_log(phone, directory)
        except Exception:
            pass
        print("\nThe timeline is in %s" % log_path)
        print("Send it with your results. Times are this computer's local time.")


# ---- main ----------------------------------------------------------------------------


def build_parser():
    parser = argparse.ArgumentParser(
        description="Measuring helper for the hardware tests in docs/release-checklist.md."
    )
    parser.add_argument("-s", "--serial", help="adb serial, when more than one device is connected")
    parser.add_argument(
        "-p", "--package", help="app package; found automatically when one KeepAlive build is installed"
    )
    parser.add_argument("-o", "--out", default="hw-results", help="where results go (default hw-results)")
    commands = parser.add_subparsers(dest="command", metavar="COMMAND")
    commands.required = True

    def add(name, run, text):
        sub = commands.add_parser(name, help=text)
        sub.set_defaults(run=run)
        return sub

    watch = add("watch", cmd_watch, "run along with a test session: checks the phone, then keeps a timeline "
                                    "of everything it reports and of the notes you type")
    watch.add_argument("id", nargs="?", help="a name for the result folder (default: session-HHMM)")
    watch.add_argument("--no-screens", action="store_true",
                       help="do not save the screen when a pre-warning or a call comes and goes")
    add("selftest", cmd_selftest, "try every control the script uses and say which ones work on this phone")
    add("state", cmd_state, "what Android reports: sound, outputs, lock, call, SIM, pre-warning, phone app")
    add("doctor", cmd_doctor, "state, plus what the app needs and what is left to do")
    add("prepare", cmd_prepare, "grant the app what the test cases need (skips its own requests)")
    add("battery", cmd_battery, "'battery default' puts the app's battery setting back to Android's default"
        ).add_argument("what", choices=("default",))

    set_ = add("set", cmd_set, "ringer normal|vibrate|silent, dnd off|priority|alarms|none, "
                               "alarm-volume N, media-volume N, airplane on|off; checked afterwards")
    set_.add_argument("what", choices=("ringer", "dnd", "alarm-volume", "media-volume", "airplane"))
    set_.add_argument("value")

    add("lock", cmd_lock, "turn the screen off (locks the phone)")
    wait = add("wait-prompt", cmd_wait_prompt, "wait until the pre-warning is posted, with a timer")
    wait.add_argument("minutes", nargs="?", type=int, default=30)
    wait.add_argument("--anyway", action="store_true", help="wait even if no check seems to be scheduled")
    add("poke", cmd_poke, "press volume down, open the shade, or post a notification from the shell"
        ).add_argument("what", choices=("volume", "shade", "notification"))

    record = add("record", cmd_record, "sample the pre-warning and the alarm players once a second, and save")
    record.add_argument("id", help="a name for the result folder, for example SND-04")
    record.add_argument("seconds", nargs="?", type=int, default=60)
    add("screen", cmd_screen, "save the screen as a picture and as a searchable description"
        ).add_argument("id", nargs="?", default="screens", help="a name for the result folder")
    add("snapshot", cmd_snapshot, "save one dump of everything, without sampling"
        ).add_argument("id", help="a name for the result folder, for example CON-02")
    fixture = add("fixture", cmd_fixture, "keep this phone's answers as a test fixture for the script")
    fixture.add_argument("label", help="the state the phone is in, for example 'idle', 'prewarning-headset', 'ringing'")
    add("volumes", cmd_volumes, "nine settings of alarm and media volume while an alarm rings"
        ).add_argument("id", nargs="?", help="a name for the result folder (default: volumes)")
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


LONG_COMMANDS = ("watch", "wait-prompt", "record", "volumes")


def main(argv=None):
    args = build_parser().parse_args(argv)
    wake = None
    try:
        phone = Phone(args.serial, args.package)
        if args.command in LONG_COMMANDS:
            wake = keep_computer_awake()
            if not wake:
                print("Note: this script could not stop the computer from going to sleep.")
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
