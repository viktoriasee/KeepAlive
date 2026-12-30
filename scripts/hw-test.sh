#!/usr/bin/env bash
#
# Helper for the hardware cases in docs/release-checklist.md.
#
# It puts a phone into the state a case needs (ringer mode, alarm volume, Do Not
# Disturb), pokes the alarm the way a user would (volume key, notification shade,
# a notification from another app) and records what Android reports while the
# "Are you there?" prompt is up. It does not listen: whether the speaker and the
# headset play is for the tester to hear and to write down.
#
# It cannot start a prompt. The app's receivers are not exported, so the prompt
# has to come from a real check period (see "Common setup" in the checklist).
#
# Works with adb alone, no root. Release builds strip their logcat output, so
# everything here reads dumpsys; the logcat excerpt is only useful on debug builds.
#
# Usage: scripts/hw-test.sh [-s SERIAL] [-p PACKAGE] [-o DIR] COMMAND [ARGS]
# Run it with "help" for the commands.

set -u

SERIAL=""
PKG=""
OUT_ROOT="hw-results"

PROMPT_NOTIFICATION_ID=1
SOUNDLESS_CHANNEL="AlertNotificationSilentChannel"
ALARM_SERVICE="AreYouThereAlarmService"
KNOWN_PACKAGES="io.keepalive.android io.keepalive.lite.android io.keepalive.android.debug io.keepalive.lite.android.debug"

die() { echo "error: $*" >&2; exit 1; }
note() { echo "  $*"; }

adb_() {
    if [ -n "$SERIAL" ]; then adb -s "$SERIAL" "$@"; else adb "$@"; fi
}
sh_() { adb_ shell "$@" 2>&1 | tr -d '\r'; }

usage() {
    cat <<'EOF'
Usage: scripts/hw-test.sh [-s SERIAL] [-p PACKAGE] [-o DIR] COMMAND [ARGS]

  doctor                 Check the phone, the app and its permissions.
  state                  Print ringer mode, Do Not Disturb, alarm volume, audio
                         outputs, lock, call and prompt state.
  set ringer MODE        MODE is normal, vibrate or silent.
  set dnd MODE           MODE is off, priority, alarms or none.
  set alarm-volume N     0 turns alarms all the way down.
  set airplane on|off
  lock                   Turn the screen off (locks the phone).
  wait-prompt [MINUTES]  Wait until the prompt is posted (default 30).
  poke volume            Press volume down three times        (STP-01).
  poke shade             Open and close the notification shade (STP-02).
  poke notification      Post a notification from the shell    (SND-05).
  record ID [SECONDS]    Sample the prompt and the alarm once a second (default
                         60) and save everything under DIR/<run>/<ID>/.
  snapshot ID            Save one dump of everything, without sampling.

  -s SERIAL   adb serial, when more than one device is connected.
  -p PACKAGE  App package. Found automatically when one KeepAlive build is installed.
  -o DIR      Where results go (default hw-results).
EOF
}

# ---- device and package --------------------------------------------------------

require_device() {
    command -v adb >/dev/null 2>&1 || die "adb is not installed"
    local state
    state=$(adb_ get-state 2>&1 | tr -d '\r')
    [ "$state" = "device" ] || die "no phone answers on adb ($state). On GrapheneOS set the USB-C port to On, see SYS-04."
}

find_package() {
    [ -n "$PKG" ] && return
    local installed found="" p
    installed=$(sh_ pm list packages)
    for p in $KNOWN_PACKAGES; do
        if echo "$installed" | grep -qx "package:$p"; then
            found="$found $p"
        fi
    done
    # shellcheck disable=SC2086
    set -- $found
    [ $# -eq 0 ] && die "no KeepAlive build is installed"
    [ $# -gt 1 ] && die "more than one KeepAlive build is installed ($*), choose one with -p"
    PKG=$1
}

app_uid() {
    sh_ cmd package list packages -U "$PKG" | sed -n "s/^package:$PKG uid:\([0-9]*\).*/\1/p" | head -n 1
}

prop() { sh_ getprop "$1"; }

# ---- reading state -------------------------------------------------------------

ringer_mode() {
    # "- mode (internal) = SILENT" under the "Ringer mode:" heading
    sh_ dumpsys audio | grep -m1 -i 'mode (internal)' | sed 's/.*= *//'
}

dnd_mode() {
    case "$(sh_ settings get global zen_mode)" in
        0) echo "off" ;;
        1) echo "priority only" ;;
        2) echo "total silence" ;;
        3) echo "alarms only" ;;
        *) echo "unknown" ;;
    esac
}

alarm_volume() {
    sh_ cmd media_session volume --stream 4 --get | grep -m1 -i 'volume is'
}

audio_outputs() {
    # the "Devices:" line of the alarm stream names where an alarm would go
    sh_ dumpsys audio | awk '/- STREAM_ALARM:/{f=1} f&&/Devices:/{sub(/^[ \t]*/,""); print; exit}'
}

lock_state() {
    local w
    w=$(sh_ dumpsys window)
    if echo "$w" | grep -qE 'mDreamingLockscreen=true|isKeyguardShowing=true|mShowingLockscreen=true|KeyguardShowing=true'; then
        echo "locked"
    else
        echo "unlocked"
    fi
}

call_state() {
    case "$(sh_ dumpsys telephony.registry | grep -m1 'mCallState=' | sed 's/.*mCallState=//')" in
        0) echo "no call" ;;
        1) echo "ringing" ;;
        2) echo "in a call" ;;
        *) echo "unknown" ;;
    esac
}

# the prompt's notification record, or nothing
prompt_record() {
    sh_ dumpsys notification --noredact |
        grep -E "NotificationRecord.*pkg=$PKG .*id=$PROMPT_NOTIFICATION_ID " | head -n 1
}

prompt_state() {
    local rec
    rec=$(prompt_record)
    if [ -z "$rec" ]; then
        echo "none"
    elif echo "$rec" | grep -q "$SOUNDLESS_CHANNEL"; then
        echo "posted, the app owns the sound (alarm)"
    else
        echo "posted, the notification makes the sound (fallback)"
    fi
}

alarm_service_state() {
    if sh_ dumpsys activity services "$PKG" | grep -q "ServiceRecord.*$ALARM_SERVICE"; then
        echo "running"
    else
        echo "not running"
    fi
}

# the app's alarm players as Android lists them: one line each
alarm_players() {
    local uid=$1
    sh_ dumpsys audio | grep -E "u/pid: ?$uid/" | grep 'USAGE_ALARM'
}

print_state() {
    echo "phone:          $(prop ro.product.model), Android $(prop ro.build.version.release) (API $(prop ro.build.version.sdk)), $(prop ro.build.display.id)"
    echo "app:            $PKG $(sh_ dumpsys package "$PKG" | grep -m1 versionName | sed 's/^ *//')"
    echo "ringer:         $(ringer_mode)"
    echo "do not disturb: $(dnd_mode)"
    echo "alarm volume:   $(alarm_volume)"
    echo "alarm output:   $(audio_outputs)"
    echo "screen:         $(lock_state)"
    echo "call:           $(call_state)"
    echo "prompt:         $(prompt_state)"
    echo "alarm service:  $(alarm_service_state)"
}

# ---- commands ------------------------------------------------------------------

cmd_doctor() {
    print_state
    echo
    echo "permissions:"
    local perms p
    perms=$(sh_ dumpsys package "$PKG")
    for p in SEND_SMS POST_NOTIFICATIONS READ_PHONE_STATE CALL_PHONE; do
        if echo "$perms" | grep -q "android.permission.$p: granted=true"; then
            note "$p: granted"
        else
            note "$p: NOT granted"
        fi
    done
    note "usage access:           $(sh_ cmd appops get "$PKG" GET_USAGE_STATS | head -n 1)"
    note "alarms & reminders:     $(sh_ cmd appops get "$PKG" SCHEDULE_EXACT_ALARM | head -n 1)"
    note "display over other apps: $(sh_ cmd appops get "$PKG" SYSTEM_ALERT_WINDOW | head -n 1)"
    note "restricted settings:    $(sh_ cmd appops get "$PKG" ACCESS_RESTRICTED_SETTINGS | head -n 1)"
    if sh_ dumpsys deviceidle whitelist | grep -q "$PKG"; then
        note "battery optimisation:   off for the app (good)"
    else
        note "battery optimisation:   ON for the app (SET-03)"
    fi
    echo
    echo "A line this script could not read shows empty or 'unknown': check it on the phone."
}

cmd_set() {
    local what=${1:-} value=${2:-}
    case "$what" in
        ringer)
            case "$value" in
                normal|vibrate|silent) ;;
                *) die "ringer mode is normal, vibrate or silent" ;;
            esac
            sh_ cmd audio set-ringer-mode "$(echo "$value" | tr '[:lower:]' '[:upper:]')" >/dev/null
            ;;
        dnd)
            case "$value" in
                off|priority|alarms|none) ;;
                *) die "dnd mode is off, priority, alarms or none" ;;
            esac
            sh_ cmd notification set_dnd "$value" >/dev/null
            ;;
        alarm-volume)
            case "$value" in
                ''|*[!0-9]*) die "alarm-volume needs a number" ;;
            esac
            sh_ cmd media_session volume --stream 4 --set "$value" >/dev/null
            ;;
        airplane)
            case "$value" in
                on) sh_ cmd connectivity airplane-mode enable >/dev/null ;;
                off) sh_ cmd connectivity airplane-mode disable >/dev/null ;;
                *) die "airplane is on or off" ;;
            esac
            ;;
        *) die "set what? ringer, dnd, alarm-volume or airplane" ;;
    esac
    # the shell commands differ between Android versions and fail quietly, so show
    #  what the phone says afterwards and let the tester compare
    echo "now: ringer '$(ringer_mode)', do not disturb '$(dnd_mode)', $(alarm_volume)"
    echo "If this is not what you asked for, set it on the phone."
}

cmd_lock() {
    sh_ input keyevent KEYCODE_SLEEP >/dev/null
    sleep 2
    echo "screen: $(lock_state)"
}

cmd_wait_prompt() {
    local minutes=${1:-30} waited=0
    echo "Waiting up to $minutes min for the prompt. Do not unlock the phone: an unlock answers it."
    while [ "$waited" -lt $((minutes * 60)) ]; do
        if [ -n "$(prompt_record)" ]; then
            echo "$(date '+%H:%M:%S') prompt: $(prompt_state)"
            return 0
        fi
        sleep 5
        waited=$((waited + 5))
    done
    die "no prompt after $minutes min"
}

cmd_poke() {
    case "${1:-}" in
        volume)
            for _ in 1 2 3; do
                sh_ input keyevent KEYCODE_VOLUME_DOWN >/dev/null
                sleep 1
            done
            echo "Pressed volume down three times."
            ;;
        shade)
            sh_ cmd statusbar expand-notifications >/dev/null
            sleep 3
            sh_ cmd statusbar collapse >/dev/null
            echo "Opened the notification shade for three seconds."
            ;;
        notification)
            sh_ cmd notification post -t "hw-test" "hw-test-$(date +%s)" "A notification from another app" >/dev/null
            echo "Posted a notification from the shell."
            ;;
        *) die "poke what? volume, shade or notification" ;;
    esac
    sleep 2
    echo "prompt: $(prompt_state); alarm service: $(alarm_service_state)"
}

result_dir() {
    local id=$1 run
    run="$(date +%Y%m%d)-$(prop ro.product.model | tr ' ' '_')-$(prop ro.build.version.release)"
    echo "$OUT_ROOT/$run/$id"
}

save_dumps() {
    local dir=$1
    print_state > "$dir/state.txt"
    sh_ dumpsys audio > "$dir/dumpsys-audio.txt"
    sh_ dumpsys notification --noredact | grep -A40 -E "NotificationRecord.*pkg=$PKG " > "$dir/notifications.txt"
    sh_ dumpsys activity services "$PKG" > "$dir/services.txt"
    sh_ dumpsys telecom > "$dir/telecom.txt"
    # empty on release builds, which strip their log calls
    adb_ logcat -d -v threadtime 2>/dev/null | tr -d '\r' |
        grep -E 'AreYouThere|AlarmSound|AlarmReceiver|DoAlertCheck|AlertService|BootBroadcastReceiver|SmsAlertSender' \
        > "$dir/logcat.txt"
}

cmd_snapshot() {
    local id=${1:-}
    [ -n "$id" ] || die "snapshot needs a case ID, for example SND-04"
    local dir
    dir=$(result_dir "$id")
    mkdir -p "$dir"
    save_dumps "$dir"
    cat "$dir/state.txt"
    echo "saved to $dir"
}

cmd_record() {
    local id=${1:-} seconds=${2:-60}
    [ -n "$id" ] || die "record needs a case ID, for example SND-04"
    local dir uid
    dir=$(result_dir "$id")
    mkdir -p "$dir"
    uid=$(app_uid)
    [ -n "$uid" ] || die "could not find the app's uid"

    print_state | tee "$dir/state.txt"
    echo
    echo "Sampling for $seconds s. Listen now: speaker, headset, restarts."

    # time, prompt, service, number of the app's alarm players, their ids
    local samples="$dir/samples.tsv" i=0 players count piids
    printf 'time\tprompt\tservice\tplayers_started\tplayer_ids\n' > "$samples"
    : > "$dir/players.txt"
    while [ "$i" -lt "$seconds" ]; do
        players=$(alarm_players "$uid")
        count=$(echo "$players" | grep -c 'state:started')
        piids=$(echo "$players" | grep -o 'piid:[0-9]*' | sort -u | tr '\n' ' ')
        printf '%s\t%s\t%s\t%s\t%s\n' "$(date '+%H:%M:%S')" "$(prompt_state)" \
            "$(alarm_service_state)" "$count" "$piids" >> "$samples"
        [ -n "$players" ] && echo "$players" >> "$dir/players.txt"
        sleep 1
        i=$((i + 1))
    done

    save_dumps "$dir"

    echo
    echo "summary for $id:"
    awk -F'\t' 'NR>1 {
            n++
            if ($2 ~ /^posted/) posted++
            if ($2 ~ /alarm/) owned++
            if ($3 == "running") running++
            if (min == "" || $4 < min) min = $4
            if ($4 > max) max = $4
            split($5, ids, " "); for (k in ids) if (ids[k] != "") seen[ids[k]] = 1
        }
        END {
            distinct = 0; for (k in seen) distinct++
            printf "  samples: %d\n  prompt posted: %d\n  app owned the sound: %d\n", n, posted, owned
            printf "  alarm service running: %d\n  alarm players started: min %d, max %d\n", running, min, max
            printf "  distinct alarm players seen: %d\n", distinct
        }' "$samples" | tee "$dir/summary.txt"
    cat <<'EOF'

How to read it: one continuous alarm shows a steady player count and a set of
player ids that does not grow. Ids that keep appearing mean the player was
restarted (the SND-04 symptom). Zero players with the prompt posted means the
notification makes the sound (fallback, SND-06). Treat this as a hint: the
verdict is what you heard.
EOF
    echo "saved to $dir"
}

# ---- main ----------------------------------------------------------------------

while getopts "s:p:o:h" opt; do
    case "$opt" in
        s) SERIAL=$OPTARG ;;
        p) PKG=$OPTARG ;;
        o) OUT_ROOT=$OPTARG ;;
        h) usage; exit 0 ;;
        *) usage; exit 2 ;;
    esac
done
shift $((OPTIND - 1))

command=${1:-help}
[ $# -gt 0 ] && shift

case "$command" in
    help) usage; exit 0 ;;
esac

require_device
find_package

case "$command" in
    doctor) cmd_doctor ;;
    state) print_state ;;
    set) cmd_set "$@" ;;
    lock) cmd_lock ;;
    wait-prompt) cmd_wait_prompt "$@" ;;
    poke) cmd_poke "$@" ;;
    record) cmd_record "$@" ;;
    snapshot) cmd_snapshot "$@" ;;
    *) usage; exit 2 ;;
esac
