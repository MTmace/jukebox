# Jukebox state manager

One program, `jukebox-state`, decides which state the jukebox is in and writes
it to `/dev/shm/jukebox_mode`:

| State | When |
| --- | --- |
| starting | from boot until Fruitbox is up |
| idle | no song and no key, knob or coin for 60 s |
| active | a song is playing, or a key / knob / coin in the last 60 s |
| attract | attract mode is on (never sleeps by itself) |
| sleep | 10 min in idle, or Pause pressed twice: screens off, music stopped, queue cleared, attract off |
| shutdown | F20 Reboot, F21 Rebuild Playlist or F22 Shut Down pressed twice |

In sleep, any key or knob PRESS (or a coin) wakes it into active and does nothing
else; knob TURNS are ignored. The one exception is the attract key (`'`): since 1.8
it wakes the jukebox and turns attract mode on, so it stays awake. Before 1.8 that
press only woke it, attract never started, and it went back to sleep 11 minutes later.

1.8 also fixes a 1.6 mistake: the status page file's setting was given the same name
as the skin state file's (`FRUITBOX_FILE`), so 1.6 never saw songs or attract mode and
slept 10 minutes after the last key press. The status box file is now `STATUS_BOX_FILE`,
and the self test checks both paths.

## Everything else only follows the state

Nothing else decides idle, active, attract or sleep on its own any more:

| Part | Reads | Shows |
| --- | --- | --- |
| Cabinet lights (`jukebox-lights.py`) | `/dev/shm/jukebox_mode` | idle look (starting, idle), active look, attract look, sleep look, off (shutdown). Key and coin events still flash the selecting / coin looks while awake. |
| Status page (`jukebox-status.py`) | `/dev/shm/jukebox_mode` | the Jukebox state row and Lights showing |
| Keypad Teensy | "S" / "A" sent by jukebox-state on sleep / wake | the waking press isn't used as a digit |

Service keys and Pause need two presses within 5 s.

## Nightly playlist reboot (1.7)

Fruitbox only reads its song folders when it starts. When the playlists changed
during the day, the 3:30 cron job (`update-jukebox.sh --nightly`) writes
`nightly-reboot` to `/dev/shm/jukebox_request`. The state manager reboots the Pi
only if the jukebox is asleep or idle (otherwise it logs "skipped" and the next
night tries again). Before rebooting it leaves `/home/mtmace/fruitbox/.start-asleep`;
at start-up it deletes that note and goes straight to sleep as soon as Fruitbox is
up, so the cabinet doesn't light up for 10 minutes in the middle of the night. A
normal reboot or power cut starts awake as before. `nightly-reboot` is not a
button on the Control page.

## Playlist keys (pad keys 1, 2, 3)

Not used. Jumping straight to a playlist was built and then removed in 1.6:
Fruitbox takes about 23 seconds for every playlist change, so stepping through
the groups isn't practical. The code is in the git history (jukebox-state 1.5)
if a faster way turns up.

Settings are at the top of `jukebox-state.py` (ACTIVE_SECONDS = 60, SLEEP_MINUTES = 10,
CONFIRM_SECONDS = 5).

## Screens stay off: Fruitbox is paused while asleep

On the Pi 5, Fruitbox drawing its screens switches the sleeping HDMI outputs
back on within 8-25 s, behind X's back (X still says "Monitor is Off"). Tested
2026-11-13: with Fruitbox paused the outputs stayed off for 60 s; resumed, they
were back on within 1 s. So sleep goes: keys to Fruitbox (stop music, clear
queue) -> 2 s -> pause Fruitbox (SIGSTOP) -> screens off. Wake: resume Fruitbox
-> screens on. Fruitbox is never left paused: it is resumed when the service
starts or stops, before F20/F21/F22, and if found paused while awake (logged
as WARNING). The log says "Fruitbox paused while asleep" / "Fruitbox resumed".

## Requests from the status page (1.4)

The status page's Control page (http://jukebox.local/control) can ask for Wake,
Sleep, Attract on / off, Reboot, Rebuild playlists and Shut down. It writes one
word to `/dev/shm/jukebox_request`; jukebox-state checks for it about once a
second, does exactly what the matching key would, deletes the file and logs
`status page asks: <word>`. Unknown words, requests older than 30 seconds, and
files not written by root or mtmace are ignored. The buttons come from
`WEB_REQUESTS` (and which ones ask "are you sure?" from `WEB_CONFIRM`) at the
top of `jukebox-state.py`, so the page only offers what the installed version can do.

## Volume after waking (1.3)

After a sleep the first song came out far too loud, although Fruitbox still
showed the set volume, until the knob was turned down and back up. Since 1.3
the state manager does that itself: one volume step up and back down (down and
back up at the maximum), so the volume ends where it was set, whatever that is.
It does this right at wake, before any song plays, and once more when the first
song after the wake starts. The log says `wake: volume re-applied` and
`first song after wake: volume re-applied`.

## Sound only to the DAC

On the Pi 5, turning the screens off and on (sleep) makes their HDMI sound
devices vanish and come back, and PipeWire moved the music onto them (no sound
from the jukebox). `51-jukebox-no-hdmi-audio.conf` is a WirePlumber 0.5 rule
that disables the HDMI sound devices, so the music can only go
Fruitbox -> Jukebox Bass -> DAC. The installer puts it in
`~/.config/wireplumber/wireplumber.conf.d/` for mtmace and restarts WirePlumber;
`off` removes it again. Screen video is not affected.

After every sleep and wake the log says `sound after sleep: ok ...` or
`WARNING sound after wake: ...` with what is wrong.

## Files

| File | What |
| --- | --- |
| jukebox-state.py | the state manager (installed to /usr/local/bin) |
| jukebox-state.service | its systemd service |
| 51-jukebox-no-hdmi-audio.conf | WirePlumber rule: no HDMI sound |
| install-state.sh | installs all of it (`off` undoes it) |

## Install

From PowerShell on the PC:

    scp -r C:\Users\MTmace\Documents\Jukebox\state-manager mtmace@Jukebox:/home/mtmace/fruitbox/

Then on the Pi (ssh mtmace@Jukebox):

    sudo bash /home/mtmace/fruitbox/state-manager/install-state.sh

Remove it:

    sudo bash /home/mtmace/fruitbox/state-manager/install-state.sh off

## Watch it

    cat /dev/shm/jukebox_mode
    tail -f /home/mtmace/fruitbox/jukebox-state.log

Self test without the Pi: `python3 jukebox-state.py --selftest`

## Screen log (1.9)

About 4 seconds after every sleep and wake, the log gets one line per HDMI port
as the Pi sees it, and each wake logs how long it was asleep:

    was asleep 28.2 hours
    screens after wake: HDMI-1: connected, signal On, enabled, X power On

The Pi can only see what it sends. "signal On" on a dark screen means the
monitor itself didn't wake. (The Samsung ultrawide stayed dark after days
asleep until its System > Source Detection was set to Manual.)
