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
        # nothing was ever set for the app: Android applies its default, which for
        #  these special accesses normally means off
        return "never set (Android's default, normally off: check on the phone)"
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
        ]


# ---- commands ------------------------------------------------------------------------


def cmd_state(phone, args):
    print("\n".join(phone.state_lines()))


def cmd_doctor(phone, args):
    cmd_state(phone, args)
    print("\npermissions:")
    package_dump = phone.shell("dumpsys", "package", phone.package)
    for permission in ("SEND_SMS", "POST_NOTIFICATIONS", "READ_PHONE_STATE", "CALL_PHONE"):
        print("  %s: %s" % (permission, parse_permission(package_dump, permission)))
    for label, op in (
        ("usage access", "GET_USAGE_STATS"),
        ("alarms & reminders", "SCHEDULE_EXACT_ALARM"),
        ("display over other apps", "SYSTEM_ALERT_WINDOW"),
        ("restricted settings", "ACCESS_RESTRICTED_SETTINGS"),
    ):
        print("  %s: %s" % (label, parse_appop(phone.shell("cmd", "appops", "get", phone.package, op))))
    if phone.package in phone.shell("dumpsys", "deviceidle", "whitelist"):
        print("  battery optimisation: off for the app (good)")
    else:
        print("  battery optimisation: ON for the app (SET-03)")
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
    directory = result_dir(phone, args)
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
        help="ringer normal|vibrate|silent, dnd off|priority|alarms|none, alarm-volume N, airplane on|off",
    )
    set_.add_argument("what", choices=("ringer", "dnd", "alarm-volume", "airplane"))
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
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
