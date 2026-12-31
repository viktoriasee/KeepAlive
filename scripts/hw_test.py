#!/usr/bin/env python3
"""Helper for the hardware cases in docs/release-checklist.md.

It puts a phone into the state a case needs (ringer mode, alarm volume, Do Not
Disturb), pokes the alarm the way a user would (volume key, notification shade, a
notification from another app) and records what Android reports while the "Are you
there?" prompt is up. It does not listen: whether the speaker and the headset play
is for the tester to hear and to write down.

It cannot start a prompt. The app's receivers are not exported, so the prompt has
to come from a real check period (see "Common setup" in the checklist).

Needs Python 3.8 or newer and adb on the PATH, nothing else. Runs on Windows, Linux
and macOS. No root. Release builds strip their logcat output, so everything here
reads dumpsys; the logcat excerpt is only useful on debug builds.

    python scripts/hw_test.py [-s SERIAL] [-p PACKAGE] [-o DIR] COMMAND [ARGS]
"""

import argparse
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
        self.package = package or self.find_package()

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

    def phone_app_lines(self):
        """The default phone app and the two settings that decide how it shows a call."""
        dialer = ""
        for line in self.shell("cmd", "telecom", "get-default-dialer").splitlines():
            if re.fullmatch(r"[A-Za-z0-9_.]+", line.strip()) and "." in line:
                dialer = line.strip()
        if not dialer:
            return ["phone app:      unknown (look under Settings > Apps > Default apps)"]
        dump = self.shell("dumpsys", "package", dialer)
        version = re.search(r"versionName=(\S+)", dump)
        return [
            "phone app:      %s, version %s" % (dialer, version.group(1) if version else "unknown"),
            "  full-screen notifications: %s"
            % parse_appop(self.shell("cmd", "appops", "get", dialer, "USE_FULL_SCREEN_INTENT")),
            "  notifications:             %s" % parse_permission(dump, "POST_NOTIFICATIONS"),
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
            "screen:         %s" % self.lock_state(),
            "call:           %s" % parse_call_state(self.shell("dumpsys", "telephony.registry")),
            "prompt:         %s" % self.prompt_state(),
            "alarm service:  %s" % self.alarm_service(),
        ] + self.phone_app_lines()


# ---- commands ------------------------------------------------------------------------


def cmd_state(phone, args):
    print("\n".join(phone.state_lines()))


def cmd_doctor(phone, args):
    cmd_state(phone, args)
    todo = []
    print("\npermissions:")
    package_dump = phone.shell("dumpsys", "package", phone.package)
    for permission, needed, remedy in (
        ("SEND_SMS", True, "In KeepAlive add an SMS contact and allow SMS when asked."),
        ("POST_NOTIFICATIONS", True, "In KeepAlive tap 'Grant permissions' and allow notifications."),
        ("READ_PHONE_STATE", False, ""),
        ("CALL_PHONE", False, ""),
    ):
        state = parse_permission(package_dump, permission)
        print("  %s: %s%s" % (permission, state, "" if needed else " (only for a call contact)"))
        if needed and state != "granted":
            todo.append(remedy)
    for label, op, needed, remedy in (
        ("usage access", "GET_USAGE_STATS", True,
         "In KeepAlive tap 'Grant permissions' and turn on usage access for KeepAlive."),
        ("alarms & reminders", "SCHEDULE_EXACT_ALARM", True,
         "Phone settings > Apps > Special app access > Alarms & reminders: allow KeepAlive."),
        ("display over other apps", "SYSTEM_ALERT_WINDOW", False, ""),
        ("restricted settings", "ACCESS_RESTRICTED_SETTINGS", False, ""),
    ):
        state = parse_appop(phone.shell("cmd", "appops", "get", phone.package, op))
        print("  %s: %s" % (label, state))
        if needed and "allow" not in state.split("never set")[0]:
            todo.append(remedy)
    if phone.package in phone.shell("dumpsys", "deviceidle", "whitelist"):
        print("  battery optimisation: off for the app (good)")
    else:
        print("  battery optimisation: ON for the app (SET-03)")
        todo.append(
            "Phone settings > Apps > KeepAlive > App battery usage: choose Unrestricted. "
            "Note for SET-03 whether the app asked for this by itself."
        )

    print("\nwhat to do:")
    if todo:
        for number, remedy in enumerate(todo, 1):
            print("  %d. %s" % (number, remedy))
        print(
            "  If a switch is greyed out, the app was installed from a file: open the app info,\n"
            "  tap the three dots and choose 'Allow restricted settings' (SET-04).\n"
            "  Then run doctor again."
        )
    else:
        print("  Nothing. The phone is ready: run 'cases' to see the guided tests.")
    print("\nA line this script could not read shows empty or 'unknown': check it on the phone.")


def cmd_set(phone, args):
    what, value = args.what, args.value
    choices = {
        "ringer": ("normal", "vibrate", "silent"),
        "dnd": ("off", "priority", "alarms", "none"),
        "airplane": ("on", "off"),
    }
    if what in choices and value not in choices[what]:
        raise Failure("%s is one of: %s" % (what, ", ".join(choices[what])))

    if what == "ringer":
        phone.shell("cmd", "audio", "set-ringer-mode", value.upper())
    elif what == "dnd":
        phone.shell("cmd", "notification", "set_dnd", value)
    elif what == "alarm-volume":
        if not value.isdigit():
            raise Failure("alarm-volume needs a number")
        phone.shell("cmd", "media_session", "volume", "--stream", STREAM_ALARM, "--set", value)
    elif what == "media-volume":
        if not value.isdigit():
            raise Failure("media-volume needs a number")
        phone.shell("cmd", "media_session", "volume", "--stream", STREAM_MUSIC, "--set", value)
    elif what == "airplane":
        phone.shell("cmd", "connectivity", "airplane-mode", "enable" if value == "on" else "disable")

    # the shell commands differ between Android versions and fail quietly, so show
    #  what the phone says afterwards and let the tester compare
    print(
        "now: ringer '%s', do not disturb '%s', %s"
        % (
            parse_ringer_mode(phone.dumpsys_audio()),
            parse_dnd_mode(phone.shell("settings", "get", "global", "zen_mode")),
            phone.alarm_volume(),
        )
    )
    print("If this is not what you asked for, set it on the phone.")


def cmd_lock(phone, args):
    phone.shell("input", "keyevent", "KEYCODE_SLEEP")
    time.sleep(2)
    print("screen: %s" % phone.lock_state())


def cmd_wait_prompt(phone, args):
    print(
        "Waiting up to %d min for the prompt. Do not unlock the phone: an unlock answers it."
        % args.minutes
    )
    deadline = time.monotonic() + args.minutes * 60
    while time.monotonic() < deadline:
        state = phone.prompt_state()
        if state != PROMPT_NONE:
            print("%s prompt: %s" % (datetime.now().strftime("%H:%M:%S"), state))
            return
        time.sleep(5)
    raise Failure("no prompt after %d min" % args.minutes)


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
        time.sleep(max(0.0, 1.0 - (time.monotonic() - started_at)))

    rows = ["time\tprompt\tservice\tplayers_started\tplayer_ids"]
    rows += ["%s\t%s\t%s\t%d\t%s" % (t, p, s, n, " ".join(ids)) for t, p, s, n, ids in samples]
    write(directory / "samples.tsv", "\n".join(rows) + "\n")
    write(directory / "players.txt", "".join(line + "\n" for line in player_lines))
    save_dumps(phone, directory)

    summary = summarise(samples)
    write(directory / "summary.txt", "\n".join(summary) + "\n")
    print("\nsummary for %s:" % args.id)
    print("\n".join("  " + line for line in summary))
    print(HOW_TO_READ)
    print("saved to %s" % directory)


# ---- guided runs ---------------------------------------------------------------------
#
# A case is a list of steps. The script does what it can and tells the tester what
# is left to do by hand:
#   ("do", text)            the tester does it and presses Enter
#   ("ask", text)           the tester answers; the answer is saved as the result
#   ("set", what, value)    as the set command
#   ("lock",)  ("wait",)    lock the phone, wait for the prompt
#   ("record", seconds)     as the record command
#   ("poke", what)          as the poke command
#   ("show",)               print the prompt and the alarm service
#   ("snapshot",)           save the dumps

SETUP_FIRST = ("do", "Open KeepAlive on the phone and check four things. Nothing to wait for yet.\n"
               "         a) The only SMS contact is a test number, not a real emergency contact.\n"
               "         b) The check period is 0.17 hours.\n"
               "         c) The waiting time for confirmation is 10 minutes.\n"
               "         d) Monitoring is switched on.\n"
               "       If the app is not set up yet, stop with Ctrl+C and run SETUP first.")
RING = [("lock",), ("wait",)]
HEADSET_ON = ("do", "Connect the Bluetooth headset and leave it on the table, connected.")
HEADSET_OFF = ("do", "Disconnect every headset.")
ANSWER = ("do", "Answer the prompt with 'I'm OK'.")
RESTORE = [("set", "ringer", "normal"), ("set", "dnd", "off")]

CASES = {
    "SETUP": ("SET-01 to SET-04 on a fresh install", [
        ("do", "Install the build under test and open it. Do not grant anything yet."),
        ("do", "Tap 'Grant permissions' once and answer every request that follows."),
        ("ask", "SET-01: did the requests follow one another without a second tap?"),
        ("do", "Add an SMS test contact, before any prompt has appeared."),
        ("ask", "SET-02: was the SMS permission requested when you added the contact?"),
        ("ask", "SET-04: was a permission blocked until 'Allow restricted settings', and did the app explain it?"),
        ("ask", "SET-03: did the app ask to turn battery optimisation off?"),
        ("do", "Set the check period to 0.17 hours and the waiting time to 10 minutes. Turn monitoring on."),
        ("snapshot",),
        ("do", "Now run 'doctor' and follow its list until it says 'Nothing'."),
    ]),
    "SND-02": ("Silent mode, no headset: the alarm rings", [
        SETUP_FIRST, HEADSET_OFF, ("set", "ringer", "silent")] + RING + [
        ("record", 60),
        ("ask", "Did the speaker ring the whole time, and did the phone vibrate?"),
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
        ("ask", "Does the slider go to zero? (If 'state' still shows 1, it does not: stop here.)")] + RING + [
        ("record", 30),
        ("ask", "What did you hear, and did anything warn you that alarms are muted?"),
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
        ("do", "Unlock the phone with fingerprint or PIN. Do not tap 'I'm OK'."),
        ("show",),
        ("ask", "Did the prompt and the sound end at once?"),
        ("do", "Lock the phone and wait 12 minutes."),
        ("ask", "Did any alert SMS go out? (It must not.)")]),
    "CAL-01": ("A call during the prompt: KEEP-05, CAL-01, CAL-02, CAL-03", [
        SETUP_FIRST, HEADSET_OFF, ("set", "ringer", "normal"),
        ("do", "Have a second phone ready to call this one.")] + RING + [
        ("do", "Call the test phone now and let it ring. Press Enter as soon as it rings."),
        ("record", 20),
        ("ask", "KEEP-05: did the alarm stop when the call came in?"),
        ("ask", "CAL-01: is the caller shown clearly, not blurred behind the prompt?"),
        ("ask", "CAL-02: can you answer without PIN or fingerprint? Which phone app?"),
        ("do", "Hang up on both phones."),
        ("record", 30),
        ("ask", "CAL-01: did the prompt and the alarm come back after the call?"),
        ("do", "Call again, answer, and unlock the phone during the call."),
        ("ask", "CAL-03: is the hang-up button visible and usable the whole time?"),
        ("do", "Hang up."),
        ANSWER]),
    "CAL-02": ("A call with the phone app's full-screen notifications off, then on", [
        SETUP_FIRST, HEADSET_OFF, ("set", "ringer", "normal"),
        ("show",),
        ("do", "Compare the three lines above with the phone: Settings > Apps > Special app access > "
               "Full-screen notifications, and the phone app's notification switch."),
        ("ask", "Phone app and version as shown on the phone (for example Fossify Phone 1.11.1)?"),
        ("ask", "Full-screen notifications for the phone app: allowed or not, as shown on the phone?"),
        ("ask", "Normal notifications for the phone app: allowed or not?"),
        ("do", "Part 1. Turn the phone app's full-screen notifications OFF. Leave its notifications on."),
        ("do", "Have a second phone ready to call this one.")] + RING + [
        ("do", "Call the test phone now and let it ring. Press Enter as soon as it rings."),
        ("record", 20),
        ("ask", "OFF: what is in front? (call screen, the pre-warning, Android's unlock prompt, blurred caller)"),
        ("ask", "OFF: can you answer the call without PIN or fingerprint?"),
        ("ask", "OFF: go back once, then once more. What does each back gesture lead to?"),
        ("do", "Hang up on both phones. Answer the prompt with 'I'm OK' if it is still up."),
        ("do", "Part 2. Turn the phone app's full-screen notifications ON."),
        ("show",)] + RING + [
        ("do", "Call the test phone now and let it ring. Press Enter as soon as it rings."),
        ("record", 20),
        ("ask", "ON: what is in front?"),
        ("ask", "ON: can you answer the call without PIN or fingerprint?"),
        ("do", "Hang up on both phones."),
        ("record", 30),
        ("ask", "ON: did the pre-warning and the alarm come back after the call?"),
        ANSWER,
        ("do", "Put full-screen notifications back the way you normally have them."),
        ("do", "To compare phone apps, change the default under Settings > Apps > Default apps > "
               "Phone app and run CAL-02 again. Each run gets its own folder.")]),
    "SND-HEADSET": ("Headset: does the speaker ring too, and what makes the headset louder", [
        SETUP_FIRST, HEADSET_ON, ("set", "ringer", "normal"),
        ("set", "alarm-volume", "2"), ("set", "media-volume", "3")] + RING + [
        ("show",),
        ("record", 30),
        ("ask", "Does the phone's speaker ring while the headset is connected?"),
        ("ask", "Does the headset play? How loud, roughly (quiet, medium, loud)?"),
        ("do", "Hold the headset to your ear. The script now turns the ALARM volume up."),
        ("set", "alarm-volume", "7"),
        ("show",),
        ("ask", "Alarm volume up: did the headset get louder? Did the speaker?"),
        ("do", "Keep listening. The script now turns the MEDIA volume up as well."),
        ("set", "media-volume", "25"),
        ("show",),
        ("ask", "Media volume up: did the headset get louder? Did the speaker?"),
        ("record", 30),
        ANSWER,
        ("set", "media-volume", "5"),
        ("do", "Set the alarm and media volume back to what you normally use.")]),
    "CON-02": ("After the waiting time: CON-02 and PST-01", [
        SETUP_FIRST,
        ("do", "Set up two enabled test contacts and one disabled one. Have their phones at hand.")] + RING + [
        ("do", "Do not answer. Wait for the waiting time to run out (10 minutes), then press Enter."),
        ("snapshot",),
        ("ask", "CON-02: how many alert SMS did each contact get? (Enabled: one each. Disabled: none.)"),
        ("ask", "PST-01: what does the phone show and play after the alert?"),
        ("do", "Unlock the phone and turn monitoring on again.")]),
    "SYS-02": ("Airplane mode when the alert is due (needs USB, not Wi-Fi debugging)", [
        SETUP_FIRST] + RING + [
        ("set", "airplane", "on"),
        ("do", "Do not answer. Wait until the waiting time has run out, plus five minutes."),
        ("snapshot",),
        ("ask", "What does the phone show while it cannot send?"),
        ("set", "airplane", "off"),
        ("do", "Wait five minutes."),
        ("snapshot",),
        ("ask", "Did the alert SMS arrive after the network came back, or were you told it failed?"),
        ("do", "Unlock the phone and turn monitoring on again.")]),
    "SYS-01": ("Reboot: the prompt before the first unlock", [
        SETUP_FIRST,
        ("do", "Restart the phone by hand. Do NOT unlock it. Leave it for 12 minutes."),
        ("ask", "Did the prompt appear and ring before the first unlock?"),
        ("show",),
        ("ask", "Did the line above show a state, or did adb not answer before the unlock?"),
        ("do", "Unlock the phone."),
        ("ask", "Was the prompt answered by the unlock, with no alert SMS afterwards?"),
        ("snapshot",)]),
}


def cmd_cases(phone, args):
    print("Guided cases. Start one with: run ID\n")
    for case_id, (title, _) in CASES.items():
        print("  %-14s %s" % (case_id, title))
    print("\nStart with SETUP on a fresh install. Each run asks what you saw and heard")
    print("and saves your answers with the recordings.")


def cmd_run(phone, args):
    case_id = args.id.upper()
    if case_id not in CASES:
        raise Failure("no guided case '%s'. Run 'cases' for the list." % args.id)
    title, steps = CASES[case_id]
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
    for number, step in enumerate(steps, 1):
        kind = step[0]
        print("[%d/%d] " % (number, len(steps)), end="")
        if kind == "do":
            print("YOU: %s" % step[1])
            input("       Press Enter when done. ")
        elif kind == "ask":
            answer = input("YOU: %s\n       Your answer (yes, no, or a note): " % step[1]).strip()
            answers.append("%s\n  -> %s" % (step[1], answer or "(no answer)"))
        elif kind == "set":
            print("script: set %s %s" % (step[1], step[2]))
            cmd_set(phone, argparse.Namespace(what=step[1], value=step[2]))
        elif kind == "lock":
            print("script: lock the phone (the screen goes dark)")
            cmd_lock(phone, args)
        elif kind == "wait":
            print("script: wait for the pre-warning. Nothing to do for about 10 minutes:")
            print("        leave the phone locked and do not touch it.")
            cmd_wait_prompt(phone, argparse.Namespace(minutes=30))
        elif kind == "record":
            print("script: record for %d s" % step[1])
            record_into(phone, argparse.Namespace(id=args.id, seconds=step[1]), directory)
        elif kind == "poke":
            print("script: poke %s" % step[1])
            cmd_poke(phone, argparse.Namespace(what=step[1]))
        elif kind == "show":
            print("script: prompt: %s; alarm service: %s" % (phone.prompt_state(), phone.alarm_service()))
            print("        alarm %s; media %s"
                  % (phone.stream_volume(STREAM_ALARM), phone.stream_volume(STREAM_MUSIC)))
            line = "\n".join(phone.phone_app_lines())
            print(line)
            answers.append(line)
        elif kind == "snapshot":
            print("script: save the dumps")
            save_dumps(phone, directory)
        print()

    write(directory / "result.txt", "\n".join(answers) + "\n")
    print("Done. Your answers and the recordings are in %s" % directory)
    print("Copy result.txt into the release issue.")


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


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        args.run(Phone(args.serial, args.package), args)
    except Failure as failure:
        print("error: %s" % failure, file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        print("\nstopped")
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
