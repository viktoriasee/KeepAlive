# Findings from the hardware tests

What the runs on real phones showed, case by case. Each entry says when and on what it
was seen. The list of cases is in [`regression-cases.yml`](regression-cases.yml); what
to test is in [`release-checklist.md`](release-checklist.md).

Phones: a Pixel 9 and a Pixel 6, both with GrapheneOS and Android 17. Builds: KeepAlive
1.5.3 and 1.5.3-lite, and the test build of 30 December 2026. All runs were on
31 December 2026 and 1 January 2027 unless an entry says otherwise.

## SND-03

With a headset the phone only vibrated or the headset stayed silent.

Test build of 30 Dec 2026 on a Pixel 6 (GrapheneOS, Android 17) with a Bluetooth
headset: the speaker rings too, the sound is continuous, and Android lists one alarm
player for the app. The speaker follows the alarm volume alone. The headset depends on
both volumes: at alarm 7 of 7 it is at medium loudness even at media 3 of 25, at alarm 1
it stays quiet even at media 25, and with both low it is not audible. A clock alarm
(com.android.deskclock 17) behaves the same, twice over nine settings, so this is how
Android plays an alarm, not something KeepAlive does. Android's own figures for those
runs: the alarm stream's step for the speaker followed the alarm volume set by the
script (1, 4, 7), its step for the headset stayed at 6 throughout, and the media
stream's step for the headset followed the media volume. The alarm slider in the phone's
settings does the same: with the headset connected, moving it from 6 to 3 changed the
speaker's alarm step and left the headset's at 6. On the locked phone only the media
volume (shown with a Bluetooth sign) can be changed by hand.

## SND-04

With a headset the alarm plays on the speaker only and restarts irregularly.

No test names the speaker or the second player. main at e806449 still starts a second
player on the speaker (AlarmSound.alsoOnSpeaker); the fix of the test build of 30 Dec
2026 is not in this tree. An emulator has no second output, so a test in CI needs the
choice of players to be a function that a unit test can call. Until then
scripts/hw_test.py record counts the players on a phone.

## SND-05

A notification from another app ends the repeating sound.

Follows from playing on the alarm stream from a service, which no test asserts against
real Android. Candidate for an instrumented test: start the alarm, post a notification,
assert AreYouThereAlarm.isPlaying.

## SND-09

Hearing aids, unknown whether the pre-warning reaches them.

Planned, no device yet. A used hearing aid is enough, also one with a broken microphone:
streaming needs only its receiver and the radio. What to look for, to be confirmed with
the audiologist: (1) an ASHA device (Android's protocol over Bluetooth Low Energy; for
example older ReSound, Oticon, Starkey or Widex models), which Android lists as a
hearing aid and which has not been tested at all; AlarmSound names this device type. (2)
A device that uses classic Bluetooth (Phonak, Unitron) connects like the headset already
tested in SND-03 and adds little. (3) Bluetooth LE Audio devices are the newest and
probably need the Pixel 9. To test: pair under Settings > Accessibility > Hearing
devices, check with `state` that the alarm stream lists the hearing aid, then run SND-
VOLUMES-CLOCK and SND-VOLUMES. Android's audio routing for hearing devices (ringtones
and alarms, media, calls, system sounds, each to the hearing device or the phone
speaker) is a test factor of its own. Not known: whether ASHA works on GrapheneOS as on
stock Pixel OS.

## STP-02

Pulling down the quick settings stops the sound.

Tapping the pre-warning's notification
counts as the answer and ends the alarm (after unlocking, if the phone is locked). Only
pulling the shade down must leave it ringing. Candidate for an instrumented test with
the shade opened by UI Automator.

## STP-04

With apps to monitor set, unlocking does not count.

Opening the monitored app does not end the
pre-warning right away. It is counted when the waiting time runs out: the pre-warning
then goes away and no alert is sent.


Not tested on a phone. On a current Android the setting only serves a phone without a
screen lock. Whether to keep it was asked in keepalivedev/KeepAlive#263.

## STP-05

With the full-screen prompt off, the pre-warning shows nothing on a locked phone, and its text promises a tap that does not confirm.

Seen on a Pixel 9 with "Show full-screen 'Are you there?' prompt" switched off. Two
things. (1) When the pre-warning comes the screen stays dark: only the alarm sounds, and
the notification is not seen until the screen is woken by hand. Something rings and the
phone shows nothing. Proposed: the notification should come up on the lock screen. (2)
The notification says "Tap here to confirm you're OK", but on the locked phone a tap
asks to unlock, and the unlock is what ends the pre-warning. The text is the same locked
and unlocked. Proposed: say "Unlock to confirm" while the phone is locked. Both matter
because someone may switch the full-screen prompt off to keep calls answerable (see
CAL-02). To be decided by the maintainer.

## STP-06

On the lock screen the pre-warning is grouped with a second notification that says
"Unlock to view", and its text is cut off.

Seen on 2 January 2027 on a phone set to German, with the full-screen prompt off and one
other notification already present. The lock screen shows one entry for Keep Alive with
three lines: the app name and age, "Unlock to view", and the start of the pre-warning
("Sind Sie noch da? Tippen Sie hier, um zu best..."). A tap unfolds it into two folded
notifications. The lower one is the pre-warning and can be unfolded without unlocking.
The upper one can only be seen after unlocking, and the unlock ends the pre-warning, so
it is never seen.

From the source: while the app plays the alarm itself, AreYouThereAlarmService shows a
notification of its own, as every foreground service must. It is built without
setVisibility, so it is private, and Android hides its content on the lock screen. The
pre-warning's notification is public. Android groups the two because they come from the
same app. The pre-warning's short text and its long text are the same string, so the
folded form shows a sentence cut off in the middle.

Possible changes, for the maintainer to judge: use the pre-warning's notification as
the service's notification, so that there is only one; or mark the service's
notification public. Give the folded form a short text of its own and keep the long one
for the unfolded form. A tap on the notification opens an activity, which Android only
does after an unlock; a button with a broadcast and setAuthenticationRequired(false)
(Android 12 and later) could confirm without unlocking.


Reported as keepalivedev/KeepAlive#262.

## CAL-02

With Fossify Phone the call stays behind the unlock prompt.

Caused by the phone app, not by KeepAlive. On a Pixel 9 (GrapheneOS, Android 17) a call
that meets a window over the lock screen was tested with two windows and two phone apps.
With Fossify Phone 1.11.1 the unlock prompt is on top and the call screen comes after
going back twice, during KeepAlive's pre-warning and while a clock app's alarm rings.
With GrapheneOS's own phone app 23.0 the call shows normally in both. The phone app's
full-screen notification makes no difference, allowed or refused. Linphone, Signal and
Threema also show their call screen during the pre-warning; WhatsApp does not. To be
Reported as FossifyOrg/Phone#974.

What Android reports, Pixel 6, 2 January 2027 (fixtures pixel6-android17-prewarning-ringing
and -ringing-headset): with a call during the pre-warning the focus is on the unlock
prompt (DeviceEntryView) and Fossify's CallActivity is open behind it; with a call and no
pre-warning CallActivity itself has the focus. While the phone rings KeepAlive takes its
notification and its prompt away and stops the alarm sound; after the call the
pre-warning comes back. Heard and seen by the tester as well.

## CAL-05

In the last five minutes before the alert the prompt does not step aside for a call.

By design. A call can last longer than the time left to answer, and the alert would go
out from behind the call. Two cases on a phone, both with an incoming call: one that
arrives in the last five minutes (the prompt stays), and one that is answered earlier
and kept going (the prompt comes back during the call, five minutes before the alert).
An outgoing call needs an unlock, which answers the prompt.

## SET-03

Unclear what the app needs from the battery settings, and when it asks.

The app does not ask for an exemption from battery optimisation and does not need one:
Android's default, "optimised", is what it runs under. It warns when the battery setting
is "restricted" (background activity blocked), and it asks to stop Android from removing
the permissions of unused apps. The request seen in 1.5.3-alpha after the SMS permission
was probably that one. Hardware tests must run with the default setting: an exempt app
is not held back by Doze.

## CON-01

A second SMS contact is missing in the Settings list and cannot be removed.

SettingsActivityTest checks that the contact form scrolls, not the list. The fix of the
test build of 30 Dec 2026 is not in this tree. Candidate for an instrumented test with
three contacts at a large font scale.

## SYS-01

Reboot during the idle time, unknown whether the prompt appears before the first unlock.

The receiver is driven with simulated boot intents. A real reboot is only tested by
hand. Two hardware cases: the pre-warning before the first unlock, and the alert SMS
going out before the first unlock when the waiting time runs out as well. The second is
the hard one, because the phone's storage is still locked. It needs a SIM without a PIN
lock: a locked SIM cannot send at all, which the app cannot help but the user should be
told (see SYS-07).

## SYS-02

Network outage at the time of the alert.

The retry of #259 is unit-tested with faked send results. Airplane mode and no service
are not told apart. On a phone the second needs a blockout (Faraday) bag or a place
known to have no reception.

## SYS-07

The app does not tell the user when there is no usable SIM.

Without a SIM, or with the SIM switched off, no alert SMS can go out. Someone who calls
over Wi-Fi with a messenger may not notice a missing SIM. SmsAlertSender has the SIM
check commented out, so that an alert is never held back by mistake. Seen on a Pixel 6
without a SIM (test build of 30 Dec 2026, GrapheneOS, Android 17): the main screen says
nothing about it, and there is no notification, before the waiting time. After the
waiting time ran out the main screen shows "monitoring is not active, restart
monitoring" and no new notification. The only sign was one notification about a failed
SMS from an earlier alert, by then 52 minutes old; neither the test SMS nor the new
alert renewed it. Proposed: keep sending regardless, warn on the main screen and by
notification while the SIM is not ready, and notify again for every alert that could not
be sent. To be decided by the maintainer.


Reported as keepalivedev/KeepAlive#260. Answered by keepalivedev/KeepAlive#264: a warning
on the main screen and a notification while no SIM can send SMS, and every alert that
fails is shown again. To be tested on a phone once a build is available.
