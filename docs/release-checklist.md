# Release checklist: hardware tests

These are the cases that only a real phone can answer: what comes out of the speaker
and the headset, what the lock screen lets through, what a reboot and a dead network
do. Everything else is covered by the unit tests and the emulator tests in CI; the
mapping of every case ID to its test is in [`regression-cases.yml`](regression-cases.yml).

Run the whole list once per operating system (GrapheneOS and stock Pixel OS) before a
release. Record the result of each case with its ID.

## What the script does and what it leaves to you

[`scripts/hw_test.py`](../scripts/hw_test.py) needs a current Python 3 and adb on the
PATH, and runs on Windows, Linux and macOS. It

- checks the app's permissions and the phone's state (`doctor`, `state`),
- grants the permissions the cases need (`prepare`),
- sets ringer mode, Do Not Disturb, alarm and media volume and airplane mode (`set`),
- turns the phone app's full-screen notifications off and on for CAL-02,
- waits for the prompt (`wait-prompt`),
- presses the volume key, opens the notification shade and posts a notification from
  another app (`poke`),
- samples the prompt, the alarm service and the app's alarm players once a second and
  saves the dumps under `hw-results/` (`record`).

The quickest way through the list is the guided mode. It does what it can, tells you
what to do by hand and asks what you saw and heard:

```
python scripts/hw_test.py doctor            # what is missing, and how to fix it
python scripts/hw_test.py cases             # the guided cases
python scripts/hw_test.py run SND-04-silent # one case, step by step
```

Your answers are saved as `result.txt` next to the recordings. At the end the script
saves KeepAlive's own debug log as well, or says how to copy it from the app: from a
release build adb cannot read it. The tables below are
the reference for what each case expects.

It does not hear anything, cannot ring the phone and cannot start a prompt: the app's
receivers are not exported, so the prompt has to come from a real check period.
Listening, calling from a second phone, unlocking and reading the SMS stay with you.

The script has been checked against recorded `dumpsys` output only, not on a phone.
On the first run compare `state` with what the phone shows and report any line that
is empty or wrong.

## Common setup

1. Install the build under test. On GrapheneOS set the USB-C port to "On", or adb
   loses the phone when it locks (SYS-04).
2. To test the app's own permission requests (SET-01 to SET-04), run
   `python scripts/hw_test.py run SETUP` now, before anything is granted.
3. Run `python scripts/hw_test.py prepare`. It grants SMS, notifications, usage access,
   alarms & reminders and display over other apps, and turns Do Not Disturb off. It
   names anything the phone refused. The battery setting stays at Android's default,
   "optimised", which is what the app expects: an app exempt from battery optimisation
   is treated more kindly than on a user's phone. `battery default` puts it back.
4. In KeepAlive, which the script cannot set: enter a test contact only, because the
   alert SMS is real (SYS-05); set the check period to 0.17 hours and the waiting time
   to 10 minutes, the shortest values the app accepts; turn monitoring on.
5. Run `python scripts/hw_test.py selftest` once per phone and Android version. It tries
   every control the script uses (volumes, ringer mode, Do Not Disturb), puts things
   back, and says which ones work there. A case that needs one that does not work
   stops at its first step. (On a Pixel 6 with Android 17 and GrapheneOS everything
   works; volumes are set with `cmd audio set-volume`.)
6. Run `python scripts/hw_test.py doctor`. It lists what every case needs and what
   must be off (Do Not Disturb, a headset, a call), and says what is left to do.
7. Pair the Bluetooth headset for the headset cases. Each guided case says when to
   connect it and checks that the phone agrees.

Every guided case checks these before it starts and stops with the reason when
something is missing.

One cycle for a sound case:

```
python scripts/hw_test.py set ringer silent     # the state the case names
python scripts/hw_test.py lock
python scripts/hw_test.py wait-prompt           # about 10 minutes; do not unlock
python scripts/hw_test.py record SND-02 60      # listen while it samples
```

Answer the prompt with "I'm OK" to end a cycle, unless the case says otherwise. An
unlock also answers it (STP-03), so leave the phone locked while a case runs.

## Tier 1: every release, on both operating systems

### Sound

| ID | State | Steps | Expected | Script |
| --- | --- | --- | --- | --- |
| SND-02 | Silent, no headset | Cycle above | Rings on the speaker and vibrates until answered | `record` shows the app owning the sound and one player |
| SND-02 | Silent, setting "ring in silent mode" off | Turn the setting off, cycle | No sound; the prompt still appears | `record` shows the fallback, no alarm player |
| SND-04 | Silent, headset connected | Cycle | One continuous sound on the speaker and on the headset, no restarts | `record SND-04 120`: steady player count, player ids do not grow |
| SND-03, SND-04 | Normal, headset connected | `set ringer normal`, cycle | As above | As above |
| SND-06 | Alarm volume zero, normal mode | `set alarm-volume 0`, cycle | The notification sound plays instead of the alarm | `record` shows the fallback |
| SND-06 | Alarm volume zero, silent mode | Both, cycle | Silent. Note whether anything warns the user | `record` shows the fallback |
| SND-03 | Normal, headset connected | `run SND-HEADSET`: alarm volume up, then media volume up | The speaker rings too. Record which volume makes the headset louder | Sets and prints both volumes |
| SND-03 | Normal, headset connected | `run SND-VOLUMES`: nine settings of alarm and media volume within one pre-warning | Record how loud the headset and the speaker are at each | Sets and checks each volume |
| SND-03 | Normal, headset connected | `run SND-VOLUMES-CLOCK`: the same nine settings with a clock alarm, which plays on the same alarm channel and needs no waiting | A quick look at how Android routes an alarm. It says nothing about KeepAlive's own player: confirm with `SND-VOLUMES` | Sets and checks each volume |
| SND-01 | Any of the above | Let the prompt ring for three minutes | The sound repeats until answered | `record SND-01 180` |

### Stopping the alarm

Run these while the alarm of a sound case is ringing.

| ID | Steps | Expected | Script |
| --- | --- | --- | --- |
| STP-01 | `poke volume`, then press the real key as well | The alarm keeps ringing | Service still running after the poke |
| STP-02 | `poke shade`, then pull the shade down by hand and tap the prompt | The alarm keeps ringing | Service still running |
| SND-05 | `poke notification`, then let another app notify (a message, ntfy) | The alarm keeps ringing | Service still running |
| STP-03 | No apps to monitor set. Unlock with fingerprint or PIN | Prompt and sound end at once. No alert SMS after the waiting time | `state` shows no prompt; check again after 10 minutes |
| STP-05 | Switch KeepAlive's full-screen prompt off, lock the phone and wait for the pre-warning without touching it. Then wake the screen and tap the notification | Open. Record whether the screen comes on and shows the notification by itself, what the notification says, and what the tap does | `record` shows whether the prompt is posted while the screen is dark |
| STP-04 | One app to monitor set. Unlock | The prompt stays. Opening the monitored app ends it | `state` |

### Phone calls

A second phone calls the test phone while the prompt rings and the phone is locked.

| ID | Steps | Expected | Script |
| --- | --- | --- | --- |
| KEEP-05, CAL-01 | Call, let it ring | The alarm stops, the prompt steps aside, the call screen shows the caller | `record CAL-01 90` across the call: prompt goes and comes back |
| CAL-02 | `run CAL-02`: the same call with the phone app's full-screen notifications off, then on. Run it once per phone app: Fossify Phone and the phone app the system ships with | With the permission on, the call can be answered without PIN or fingerprint, as without a prompt. With it off, record what is in front | `state` names the phone app, its version and both notification settings |
| CAL-02 | `run CAL-02-NOPROMPT`: the same call with KeepAlive's own full-screen prompt switched off | Record whether the call then shows normally | Stops when the full-screen prompt is still on |
| CAL-02 | Comparison without KeepAlive: set an alarm in the clock app, lock the phone, call while the alarm rings over the lock screen | The same as during the pre-warning means the phone app is the cause, not KeepAlive | - |
| CAL-02 | `run CAL-02-OVERLAY`: the same call with the phone app allowed to display over other apps | Record whether it changes anything | Says when the phone app does not ask for that access |
| CAL-01 | Hang up | The prompt and the alarm come back | Same recording |
| CAL-03 | Call again, unlock during the call | The hang-up button is never covered | - |

### Setup, on a fresh install

| ID | Steps | Expected |
| --- | --- | --- |
| SET-01 | Tap "Grant permissions" once | The requests follow one another without a second tap |
| SET-02 | Add an SMS contact before any prompt | The SMS permission is requested then. Without it the main screen says no alert can be sent |
| SET-03 | Finish setup, run `doctor` | The battery setting is "optimised", not "restricted". Note what the app asked about battery or unused apps, if anything |
| SET-04 | Install the APK by hand, grant SMS and usage access | The app explains "Allow restricted settings" when a permission is blocked |
| CON-01 | Add three contacts. Largest font size, then landscape | All three are listed in Settings and can be edited and deleted |

### After the waiting time

| ID | Steps | Expected | Script |
| --- | --- | --- | --- |
| CON-02 | Two enabled contacts, one disabled. Let the waiting time run out | Each enabled contact gets exactly one alert SMS, the disabled one none | `snapshot CON-02` |
| PST-01 | Same run | Record what the phone shows and plays after the alert (open decision) | `snapshot PST-01` |
| SYS-02 | `set airplane on` before the waiting time runs out, off 15 minutes later | The SMS is sent once the network is back, or the user is told | `snapshot SYS-02` before and after |
| SYS-07 | `run SYS-07`: no SIM, or the SIM switched off, Wi-Fi on | Open: record whether the app says that no alert SMS can be sent, before and after the waiting time | `state` reports the SIM |
| SYS-02 | `run SYS-02-NOSERVICE`: radio on, but no network. In practice this needs a blockout (Faraday) bag, or a place known to have no reception | As above. Airplane mode does not stand in for this case | Dumps before and after; in a bag without a USB feed-through adb is lost meanwhile |

### Reboot

| ID | Steps | Expected |
| --- | --- | --- |
| SYS-01 | Monitoring on. Reboot, do not unlock, wait for the check period | The prompt appears and rings before the first unlock. Note whether adb answers at all before the unlock |
| SYS-01 | Unlock after the prompt | The prompt is answered, no alert follows. The debug log shows the entries from before the unlock |
| SYS-01 | `run SYS-01-ALERT`: reboot, never unlock, and let the waiting time run out as well. Needs a SIM without a PIN lock | The contact gets exactly one alert SMS, sent before the first unlock. This is the hard case for the permissions |

## Tier 3: occasionally

| ID | Steps | Expected |
| --- | --- | --- |
| SND-07 | `set dnd priority`, then `alarms`, then `none`; one cycle each | Open: record whether the alarm gets through |
| SND-08 | Watch the first seconds of a prompt | No double sound; the alarm takes over within seconds |
| CAL-05 | An incoming call in the last five minutes before the alert (with a waiting time of 10 minutes: from minute 6) | KeepAlive does not step aside: the prompt stays up and the alarm keeps ringing, so that the alert cannot go out unseen behind a call |
| CAL-05 | An incoming call in the first minutes of the waiting time, answered and kept going | The prompt steps aside for the call, and comes back with its alarm during the call, five minutes before the alert |
| KEEP-02 | KeepAlive in a secondary user profile | The notice appears; use of another profile counts as activity |
| SND-09 | Hearing aid paired under Settings > Accessibility > Hearing devices. `state`, then `run SND-VOLUMES-CLOCK` and `run SND-VOLUMES`. Repeat with Android's audio routing for alarms set to the hearing device and to the phone speaker | Planned, no device yet. Record whether the pre-warning is heard in the hearing aid, on the speaker, or both |

## Recording results

`record` and `snapshot` write to `hw-results/<date>-<model>-<Android version>/<ID>/`.
That folder is not committed. For each run keep a table like this in the release issue:

| ID | GrapheneOS | Pixel OS | Heard and seen |
| --- | --- | --- | --- |
| SND-04 silent + headset | pass | pass | speaker and headset, continuous |

What the tester heard is the result. The recording explains it and goes to the
maintainer when the two disagree.
