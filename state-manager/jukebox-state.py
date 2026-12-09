#!/usr/bin/env python3
"""Jukebox state manager: the one program that decides what state the jukebox is in.

Every other part (cabinet lights, selection lamps, status page) only follows
the state; none of them decides on its own. The state is written as one word to

    /dev/shm/jukebox_mode      starting | idle | active | attract | sleep | shutdown

(a file in memory, gone at power off). The others read it about once a second.

States (see the "Jukebox system states" doc):
  starting   from boot until Fruitbox writes its state file
  idle       no song and no key or coin for ACTIVE_SECONDS (60 s)
  active     a song is playing, or a key / knob / coin in the last 60 s
  attract    attract mode is on (it never goes to sleep by itself)
  sleep      10 min in idle, or the Pause key pressed twice:
             screens off, music stopped, queue cleared, attract off.
             Any key or knob PRESS (or a coin) wakes it into active, and that
             press does nothing else, except the attract key ('), which wakes
             it AND turns attract mode on (1.8). Knob TURNS are ignored while asleep.

1.8 also fixes 1.6 reading the wrong Fruitbox file: songs and attract mode were
invisible, so the jukebox went to sleep 10 minutes after the last key press even
in the middle of a song or in attract mode.
  shutdown   Reboot (F20), Rebuild Playlist (F21) or Shut Down (F22) pressed twice

While asleep Fruitbox is paused (SIGSTOP, resumed on wake): on the Pi 5 its
drawing switches the sleeping screens back on. It is always resumed at start,
on exit, before a service key, and whenever it is found paused while awake.

After every sleep and wake it logs where the sound goes and warns ("WARNING
sound after ...") unless it is Fruitbox -> Jukebox Bass filter -> DAC.

It also does the service keys, all pressed twice within 5 s (a guest bumping a
key can't restart the jukebox or put it to sleep):
    F20 Reboot   F21 Rebuild Playlist (update-jukebox.sh, then reboot)
    F22 Shut Down   Pause Sleep

Nightly playlist reboot (1.7): when the playlists changed during the day,
update-jukebox.sh --nightly (cron, 3:30) writes "nightly-reboot" to the
request file. Only while asleep or idle, the Pi is rebooted so Fruitbox loads
the new playlists, and comes back up asleep (screens off) instead of awake.
While someone is using the jukebox it is skipped (the next night tries again).

The cabinet lights (jukebox-lights) and the status page read
/dev/shm/jukebox_mode. It tells the keypad Teensy "S" /
"A" on sleep / wake, so the waking press isn't used as a digit.

Runs as root (systemd service jukebox-state) so it can reboot, power off and
hold the keyboards while asleep.
Log: /home/mtmace/fruitbox/jukebox-state.log  (and journalctl -u jukebox-state -f)
Test without the Pi:  python3 jukebox-state.py --selftest
"""
VERSION = "1.9"   # bump on every change; the status page shows it
# 1.9: logs each screen's state (HDMI port, signal, X power) after every sleep and wake.
# 1.7: "nightly-reboot" request (from update-jukebox.sh --nightly): reboot while asleep, start up asleep.
# 1.6: parked playlist-key code and the old jukebox_sleep clean-up removed (no behaviour change).

import glob, os, subprocess, sys, threading, time
from select import select

# ---- settings ---------------------------------------------------------------
ACTIVE_SECONDS = 60                       # no song, no key this long: active -> idle
SLEEP_MINUTES = 10                        # this long in idle: -> sleep (0 = never)
CONFIRM_SECONDS = 5                       # second press of a service key within this
RECHECK_SECONDS = 2                       # while asleep: turn screens off again if they came on
SETTLE_SECONDS = 2                        # after Fruitbox's keys, before the screens go off
AUDIO_CHECK_DELAY = 4                     # after sleep / wake, before the sound routing is checked

# Sound must go Fruitbox -> Jukebox Bass filter -> DAC (never to the screens' HDMI).
BASS_SINK = "jukebox_bass"
BASS_OUT = "jukebox_bass.output"
DAC_SINK = "alsa_output.platform-soc_107c000000_sound.stereo-fallback"
FRUITBOX_STREAMS = ("SDL Application", "fruitbox")

USER = "mtmace"
FRUITBOX = "/home/mtmace/fruitbox"
UPDATE = FRUITBOX + "/update-jukebox.sh"
START_ASLEEP_FILE = FRUITBOX + "/.start-asleep"  # written before a nightly reboot: start up asleep
START_ASLEEP_MAX_AGE = 15 * 60            # older than this (seconds) at start: ignored
LOG = FRUITBOX + "/jukebox-state.log"
MODE_FILE = "/dev/shm/jukebox_mode"       # the state, one word (read by everything else)
FRUITBOX_FILE = "/dev/shm/jukebox_state.txt"  # written by the skin: PLAYING/IDLE, ATTRACT_SONG, ATTRACT_ON
VIRTUAL_NAME = "jukebox-state keys"       # our own virtual keyboard, for keys we send Fruitbox

# service keys: key name -> (label, action); every one needs two presses
SERVICE_KEYS = {"KEY_F20": ("Reboot", "reboot"),
                "KEY_F21": ("Rebuild Playlist", "rebuild"),
                "KEY_F22": ("Shut Down", "shutdown"),
                "KEY_PAUSE": ("Sleep", "sleep")}

# Knob TURNS (ignored while asleep, they don't wake it). Knob presses are
# Left Ctrl (mute), F19 (bass flat) and F13 (lights on/off): those do wake it.
KNOB_TURNS = {"KEY_EQUAL", "KEY_MINUS",            # knob 1 volume
              "KEY_F17", "KEY_F18",                # knob 2 bass
              "KEY_F14", "KEY_F15",                # knob 3 lights dim
              "KEY_HOME", "KEY_END", "KEY_PAGEUP", "KEY_PAGEDOWN"}  # older fallbacks

# Keys sent to Fruitbox when the jukebox goes to sleep (fruitbox.ini [buttons])
FB_ATTRACT = "KEY_APOSTROPHE"             # AttractMode toggle
FB_CLEAR_QUEUE = "KEY_DELETE"             # ClearQueue
FB_SKIP = "KEY_BACKSPACE"                 # Skip: ends the song playing now
FB_VOL_UP = "KEY_EQUAL"                   # VolUp
FB_VOL_DOWN = "KEY_MINUS"                 # VolDown
MAX_VOLUME = 100                          # fruitbox.ini MaxVolume
# After a sleep, the first song played came out far too loud although Fruitbox
# still showed the set volume (2026-11-16); one step up and back down
# (what he did by hand) makes Fruitbox apply its volume again, at whatever level
# it is set to. Done right at wake, before any song plays (so nothing is heard
# loud), and once more when the first song after the wake starts, in case
# Fruitbox only picks it up then.

# Requests from the status page's Control page (1.4). The page writes one word to
# REQUEST_FILE; this checks it about once a second, does it, and deletes the file.
# The page reads WEB_REQUESTS and WEB_CONFIRM from this installed file to make its
# buttons, so a request is only offered if this version can do it.
REQUEST_FILE = "/dev/shm/jukebox_request"
REQUEST_MAX_AGE = 30                      # older than this (seconds): stale, ignored
WEB_REQUESTS = {"wake": "Wake up",
                "sleep": "Sleep",
                "attract": "Attract mode on / off",
                "reboot": "Reboot",
                "rebuild": "Rebuild playlists (then reboots)",
                "shutdown": "Shut down"}
WEB_CONFIRM = ("sleep", "reboot", "rebuild", "shutdown")   # the page asks "are you sure?" first
# Requests that are not buttons on the Control page (written by our own scripts).
OTHER_REQUESTS = {"nightly-reboot": "Reboot to load changed playlists (update-jukebox.sh --nightly)"}
NIGHTLY_OK_STATES = ("sleep", "idle")     # nightly-reboot only happens in these states

STATUS_BOX_FILE = "/dev/shm/jukebox_fruitbox.txt"  # status page skin box: VOLUME=<Fruitbox volume>, ...
# (1.6 named this FRUITBOX_FILE too, which replaced the skin state file above: songs and
# attract mode were never seen, so it slept 10 min after the last key. Fixed in 1.8.)


def log(*a):
    line = time.strftime("%Y-%m-%d %H:%M:%S ") + " ".join(str(x) for x in a)
    print(line, flush=True)
    try:
        with open(LOG, "a") as f:
            f.write(line + "\n")
    except OSError:
        pass


# ---- outside world ------------------------------------------------------------
def x(*args):
    """Run an X command (xset) as mtmace on the jukebox's display."""
    try:
        return subprocess.run(["runuser", "-u", USER, "--", "env", "DISPLAY=:0",
                               "XAUTHORITY=/home/%s/.Xauthority" % USER] + list(args),
                              capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError) as e:
        log("xset:", e)
        return ""


def screens_off():
    x("xset", "s", "off")                  # no screen saver, no automatic blanking
    x("xset", "+dpms")
    x("xset", "dpms", "0", "0", "0")
    x("xset", "dpms", "force", "off")


def screens_on():
    x("xset", "dpms", "force", "on")


def screens_are_on():
    return "Monitor is On" in x("xset", "q")


# ---- freezing Fruitbox while asleep ---------------------------------------------
# On the Pi 5, Fruitbox drawing its screens (60 frames a second) switches sleeping
# HDMI outputs back on behind X's back (tested 2026-11-13: frozen = screens stayed
# off 60 s; un-frozen = back on within 1 s). So while asleep Fruitbox is paused
# (SIGSTOP, not closed: same song list, same position) and resumed on wake.
# Safety: it is resumed at start, on any exit, before every service key, and the
# tick resumes it if it is ever found paused outside sleep.
FRUITBOX_NAME = "fruitbox"                # process name (the self test swaps in a dummy)


def fruitbox_pids():
    pids = []
    for d in glob.glob("/proc/[0-9]*"):
        try:
            with open(d + "/comm") as f:
                if f.read().strip() == FRUITBOX_NAME:
                    pids.append(int(d[6:]))
        except (OSError, ValueError):
            pass
    return pids


def is_stopped(pid):
    try:
        with open("/proc/%d/stat" % pid) as f:
            return f.read().rsplit(")", 1)[1].split()[0] in ("T", "t")
    except (OSError, IndexError):
        return False


def signal_fruitbox(sig):
    done = []
    for pid in fruitbox_pids():
        try:
            os.kill(pid, sig)
            done.append(pid)
        except OSError as e:
            log("could not signal Fruitbox", pid, e)
    return done


def freeze_fruitbox():
    import signal as _s
    return signal_fruitbox(_s.SIGSTOP)


def unfreeze_fruitbox():
    import signal as _s
    return signal_fruitbox(_s.SIGCONT)


class RealIO:
    """Everything the state machine does to the outside world (the self test fakes it)."""
    real = True

    def __init__(self, fruitbox_keys=None):
        self.fbkeys = fruitbox_keys

    def sleep_keys(self, playing, attract):
        if self.fbkeys:
            if attract:
                self.fbkeys.press(FB_ATTRACT)
            self.fbkeys.press(FB_CLEAR_QUEUE)
            if playing or attract:
                self.fbkeys.press(FB_SKIP)
            log("music stopped, queue cleared%s" % (", attract off" if attract else ""))

    def settle(self):
        time.sleep(SETTLE_SECONDS)

    def volume_nudge(self, when):
        """One volume step and back, so Fruitbox applies its volume to the sound again."""
        if not self.fbkeys:
            return
        vol = read_volume()
        first, back = (FB_VOL_DOWN, FB_VOL_UP) if vol is not None and vol >= MAX_VOLUME \
            else (FB_VOL_UP, FB_VOL_DOWN)
        self.fbkeys.press(first)
        self.fbkeys.press(back)
        log("%s: volume re-applied (volume %s, now %s)"
            % (when, "?" if vol is None else vol, read_volume()))

    def freeze(self):
        pids = freeze_fruitbox()
        log("Fruitbox paused while asleep (pid %s)" % (", ".join(map(str, pids)) or "none found"))

    def unfreeze(self, why):
        pids = [p for p in fruitbox_pids() if is_stopped(p)]
        unfreeze_fruitbox()                 # always send it: harmless if it is running
        if pids:
            log("Fruitbox resumed (%s, pid %s)" % (why, ", ".join(map(str, pids))))

    def fruitbox_paused(self):
        """True / False, or None if Fruitbox isn't running."""
        pids = fruitbox_pids()
        return None if not pids else all(is_stopped(p) for p in pids)

    def screens_off(self):
        screens_off()

    def screens_on(self):
        screens_on()

    def screens_are_on(self):
        return screens_are_on()

    def mark_asleep(self, on):
        teensy("S" if on else "A")

    def attract_on(self):
        """Press Fruitbox's attract key (used when the attract key woke it)."""
        if self.fbkeys:
            self.fbkeys.press(FB_ATTRACT)
            log("attract key woke it: attract mode turned on")

    def write_mode(self, state):
        write_file(MODE_FILE, state + "\n")

    def audio_check(self, when):
        check_audio_later(when)


def as_user(*args):
    """Run a PipeWire tool (pw-link, wpctl) as mtmace, in mtmace's audio session."""
    try:
        return subprocess.run(["runuser", "-u", USER, "--", "env",
                               "XDG_RUNTIME_DIR=/run/user/%d" % user_uid()] + list(args),
                              capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError) as e:
        log("audio check:", e)
        return ""


def user_uid():
    try:
        import pwd
        return pwd.getpwnam(USER).pw_uid
    except (ImportError, KeyError):
        return 1000


def parse_links(text):
    """pw-link -l output -> {node: set of nodes it plays into}."""
    out, src = {}, None
    for line in text.splitlines():
        if not line.strip():
            continue
        if not line[0].isspace():
            src = line.strip().rsplit(":", 1)[0]
        elif src and "|->" in line:
            dst = line.split("|->", 1)[1].strip().rsplit(":", 1)[0]
            out.setdefault(src, set()).add(dst)
    return out


def audio_problems(links):
    """What's wrong with the sound routing, as a list of sentences (empty = all good)."""
    bad = []
    fb = [n for n in FRUITBOX_STREAMS if n in links]
    if not fb:
        bad.append("Fruitbox has no sound stream (not playing yet?)")
    for n in fb:
        if links[n] != {BASS_SINK}:
            bad.append("Fruitbox (%s) plays into %s, not %s" % (n, ", ".join(sorted(links[n])), BASS_SINK))
    if links.get(BASS_OUT) != {DAC_SINK}:
        bad.append("Jukebox Bass plays into %s, not the DAC"
                   % (", ".join(sorted(links.get(BASS_OUT, ()))) or "nothing"))
    return bad


def read_text(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return ""


def screen_report():
    """One line per HDMI port, as the Pi sees it (it can't see if the monitor itself lit up):
    HDMI-1: connected, signal On, enabled, X power On"""
    xpower = "?"
    for line in x("xset", "q").splitlines():
        if "Monitor is" in line:
            xpower = line.split("Monitor is", 1)[1].strip()
    lines = []
    for d in sorted(glob.glob("/sys/class/drm/card*-HDMI-A-*")):
        port = "HDMI-" + d.rsplit("-", 1)[1]
        lines.append("%s: %s, signal %s, %s, X power %s" % (
            port, read_text(d + "/status") or "?", read_text(d + "/dpms") or "?",
            read_text(d + "/enabled") or "?", xpower))
    return lines or ["no HDMI ports found in /sys/class/drm"]


def check_audio(when):
    """Log where the sound goes; warn if it isn't Fruitbox -> Jukebox Bass -> DAC.
    Also logs each screen's state, so a screen that stays dark can be traced."""
    time.sleep(AUDIO_CHECK_DELAY)                    # let the screens' HDMI come and go first
    for line in screen_report():
        log("screens after %s: %s" % (when, line))
    default = ""
    for line in as_user("wpctl", "inspect", "@DEFAULT_AUDIO_SINK@").splitlines():
        if "node.name" in line:
            default = line.split("=", 1)[1].strip().strip('"')
            break
    bad = audio_problems(parse_links(as_user("pw-link", "-l")))
    if default != BASS_SINK:
        bad.insert(0, "default sound output is %s, not %s" % (default or "unknown", BASS_SINK))
    if bad:
        for b in bad:
            log("WARNING sound after %s: %s" % (when, b))
    else:
        log("sound after %s: ok (Fruitbox -> Jukebox Bass -> DAC)" % when)


def check_audio_later(when):
    threading.Thread(target=check_audio, args=(when,), daemon=True).start()


def teensy(msg):
    """S / A tells the keypad the jukebox is asleep / awake (so the waking press isn't a digit)."""
    ports = glob.glob("/dev/serial/by-id/*Teensy*") + glob.glob("/dev/ttyACM*")
    if ports:
        try:
            with open(ports[0], "w") as f:
                f.write(msg)
        except OSError as e:
            log("could not tell the keypad", msg, e)


def write_file(path, text):
    """Write a small file in one go (others never see half of it)."""
    tmp = "%s.%d.tmp" % (path, threading.get_ident())   # each thread its own temp file
    try:
        with open(tmp, "w") as f:
            f.write(text)
        os.chmod(tmp, 0o666)
        os.replace(tmp, path)
    except OSError as e:
        log("could not write", path, e)


def remove(path):
    try:
        os.remove(path)
    except OSError:
        pass


def read_fruitbox():
    """(file found, user song playing, attract mode on) from the skin's state file."""
    try:
        with open(FRUITBOX_FILE, encoding="utf-8", errors="ignore") as f:
            lines = [l.strip().upper() for l in f.read().splitlines()]
    except OSError:
        return False, False, False
    playing = len(lines) > 0 and lines[0] == "PLAYING"
    attract_song = "ATTRACT_SONG" in lines
    attract_on = "ATTRACT_ON" in lines
    return True, playing and not attract_song, attract_on


# ---- Fruitbox's volume -----------------------------------------------------------
def read_volume():
    """Fruitbox's volume now (VOLUME= in the status box file), or None."""
    try:
        with open(STATUS_BOX_FILE, encoding="utf-8", errors="ignore") as f:
            for line in f:
                if line.startswith("VOLUME="):
                    return int(line[7:].strip())
    except (OSError, ValueError):
        pass
    return None


class FruitboxKeys:
    """A virtual keyboard, to press Fruitbox's own keys (clear queue, skip, attract, next group)."""
    def __init__(self):
        self.ui = None
        try:
            import evdev
            from evdev import ecodes
            self.ecodes = ecodes
            keys = [ecodes.ecodes[k] for k in (FB_ATTRACT, FB_CLEAR_QUEUE, FB_SKIP,
                                                FB_VOL_UP, FB_VOL_DOWN)]
            self.ui = evdev.UInput({ecodes.EV_KEY: keys}, name=VIRTUAL_NAME)
        except Exception as e:                      # no uinput: sleep still works, music keeps going
            log("no virtual keyboard, can't stop the music on sleep:", e)

    def press(self, name):
        if not self.ui:
            return
        code = self.ecodes.ecodes[name]
        self.ui.write(self.ecodes.EV_KEY, code, 1)
        self.ui.syn()
        time.sleep(0.05)
        self.ui.write(self.ecodes.EV_KEY, code, 0)
        self.ui.syn()
        time.sleep(0.3)                             # give Fruitbox time to act on it


# ---- the state machine ----------------------------------------------------------
class Manager:
    def __init__(self, io=None, clock=time.monotonic, start_asleep=None):
        self.clock = clock
        self.io = io or RealIO()
        self.hw = getattr(self.io, "real", False)
        self.state = None
        self.last_touch = -1e9           # last key, knob or coin
        self.idle_since = None
        self.last_recheck = 0.0
        self.relit = 0
        self.slept_at = None                # clock when the screens went off (for "was asleep N hours")
        self.screens_done = False        # asleep and sleep() has turned the screens off
        # Pause's sleep runs in its own thread while the main loop ticks: one at a
        # time, or a tick that read "PLAYING" just before can undo the sleep.
        self.lock = threading.RLock()
        self.last_pause_check = -1e9
        self.renudge = False             # first song after a wake: re-apply the volume
        # after a nightly reboot: go to sleep as soon as Fruitbox is up
        self.start_asleep = take_start_asleep() if start_asleep is None else start_asleep
        self.io.mark_asleep(False)                 # left over from before a restart
        self.io.unfreeze("service started")        # never leave Fruitbox paused from before
        self.set("starting", "service started")

    @property
    def asleep(self):
        return self.state == "sleep"

    def set(self, new, why):
        if new == self.state:
            return
        old, self.state = self.state, new
        log("state: %s -> %s (%s)" % (old or "-", new, why))
        if new == "idle":
            self.idle_since = self.clock()
        self.io.write_mode(new)

    # -- inputs --
    def touch(self, key_name):
        """A key, knob or coin on the keypad or macro pad (not a service-key action)."""
        with self.lock:
            return self._touch(key_name)

    def _touch(self, key_name):
        if self.asleep:
            if key_name in KNOB_TURNS:
                return "ignored"           # knob turns don't wake it
            self.wake(key_name)
            if key_name == FB_ATTRACT:
                # The waking press never reaches Fruitbox (the keyboards are held), so
                # without this the attract key only woke it and the 10 min timer ran.
                self.io.attract_on()
            return "woke"
        self.last_touch = self.clock()
        if self.state == "idle":
            self.set("active", "key " + key_name)
        return "used"

    def tick(self):
        """About once a second: follow Fruitbox and the timers."""
        with self.lock:
            self._tick()

    def _tick(self):
        self.check_paused()
        if self.state in ("sleep", "shutdown"):
            if self.state == "sleep":
                self.keep_screens_off()
            return
        found, playing, attract = read_fruitbox()
        if self.state == "starting" and not found:
            return                          # Fruitbox not up yet
        if self.state == "starting" and self.start_asleep:
            self.start_asleep = False
            self.sleep("back asleep after the nightly playlist reboot")
            return
        now = self.clock()
        if playing:
            self.last_touch = now           # a song counts as use: idle starts 60 s after it ends
            if self.renudge:
                self.renudge = False
                self.io.volume_nudge("first song after wake")
        if attract:
            self.set("attract", "attract mode on")
        elif playing or now - self.last_touch < ACTIVE_SECONDS:
            self.set("active", "song playing" if playing else "key in the last %d s" % ACTIVE_SECONDS)
        else:
            self.set("idle", "no song, no key for %d s" % ACTIVE_SECONDS
                     if self.state != "starting" else "Fruitbox is up")
            if SLEEP_MINUTES and now - self.idle_since >= SLEEP_MINUTES * 60:
                self.sleep("%d min idle" % SLEEP_MINUTES)

    # -- sleep and wake --
    def sleep(self, why):
        with self.lock:                     # decide and switch in one go (see self.lock)
            if self.state in ("sleep", "shutdown"):
                return
            found, playing, attract = read_fruitbox()
            self.screens_done = False       # the recheck waits until the screens are off below
            self.set("sleep", why)
        self.io.mark_asleep(True)
        # Sleep means no music: attract off, queue cleared, the song playing now ended.
        self.io.sleep_keys(playing, attract)
        self.io.settle()                    # let the keys we sent (and Pause's release) go by first
        with self.lock:
            if not self.asleep:             # woken during the wait: leave Fruitbox and screens alone
                return
            self.io.freeze()                # Fruitbox's drawing would switch the screens back on
            self.io.screens_off()
            self.last_recheck, self.relit = self.clock(), 0
            self.slept_at = self.clock()
            self.screens_done = True
        self.io.audio_check("sleep")

    def wake(self, why):
        if not self.asleep:
            return
        self.last_touch = self.clock()
        self.screens_done = False
        self.set("active", "woken by " + why)
        if self.slept_at is not None:
            log("was asleep %.1f hours" % ((self.clock() - self.slept_at) / 3600.0))
        self.renudge = True
        self.io.unfreeze("woken")           # Fruitbox first, then the screens
        self.io.mark_asleep(False)
        self.io.screens_on()
        self.io.volume_nudge("wake")       # before any song plays: nothing heard loud
        if self.relit:
            log("screens had come back on by themselves %d times while asleep" % self.relit)
        self.io.audio_check("wake")

    def check_paused(self):
        """Fruitbox is paused exactly when asleep (after sleep() finished), never otherwise."""
        if self.clock() - self.last_pause_check < RECHECK_SECONDS:
            return
        self.last_pause_check = self.clock()
        paused = self.io.fruitbox_paused()
        if paused is None:
            return                          # Fruitbox not running
        if self.asleep and self.screens_done and not paused:
            log("WARNING Fruitbox running while asleep (restarted?) - pausing it again")
            self.io.freeze()
        elif not self.asleep and paused:
            log("WARNING Fruitbox was paused while %s - resuming it" % self.state)
            self.io.unfreeze("found paused while " + str(self.state))

    def keep_screens_off(self):
        # Not before sleep() has turned them off itself: turning them off early, before
        # Fruitbox's keys are sent, lets those keys switch them straight back on.
        if not self.screens_done or self.clock() - self.last_recheck < RECHECK_SECONDS:
            return
        self.last_recheck = self.clock()
        if self.io.screens_are_on():
            self.relit += 1
            if self.relit <= 3 or self.relit % 100 == 0:
                log("screens came back on without a key press (%d); off again" % self.relit)
            self.io.screens_off()


busy = threading.Event()


def take_start_asleep(path=None, now=None):
    """True (once) if a nightly reboot asked to start up asleep. Deletes the file, so a
    later reboot or power cut starts awake as usual; an old file is ignored."""
    path = path or START_ASLEEP_FILE
    try:
        age = (now if now is not None else time.time()) - os.stat(path).st_mtime
        os.remove(path)
    except OSError:
        return False
    if age > START_ASLEEP_MAX_AGE:
        log("start-asleep note ignored: %d min old" % (age // 60))
        return False
    log("starting up asleep (nightly playlist reboot)")
    return True


def take_request(path=None, now=None, owners=None):
    """The word in the status page's request file, or None. Deletes the file. Ignores
    it if stale, unknown, or written by anyone but root or the jukebox user."""
    path = path or REQUEST_FILE
    try:
        st = os.stat(path)
        with open(path) as f:
            word = f.read(40).strip().lower()
        os.remove(path)
    except OSError:
        return None
    if owners is None:
        owners = {0}
        try:
            import pwd
            owners.add(pwd.getpwnam(USER).pw_uid)
        except (ImportError, KeyError):
            pass
    if st.st_uid not in owners:
        log("request %r ignored: file not written by root or %s" % (word, USER))
        return None
    if (now if now is not None else time.time()) - st.st_mtime > REQUEST_MAX_AGE:
        log("request %r ignored: stale" % word)
        return None
    if word not in WEB_REQUESTS and word not in OTHER_REQUESTS:
        log("request %r ignored: unknown" % word)
        return None
    return word


def do_request(mgr, word, fbkeys=None):
    """Carry out a status-page request (same as the keys would)."""
    log("status page asks:", word)
    if word == "wake":
        with mgr.lock:
            if mgr.asleep:
                mgr.wake("status page")
            else:
                log("wake: already awake (%s)" % mgr.state)
    elif word == "sleep":
        threading.Thread(target=mgr.sleep, args=("status page",), daemon=True).start()
    elif word == "attract":
        if mgr.asleep:
            log("attract ignored: asleep, wake it first")
        elif not fbkeys or not fbkeys.ui:
            log("attract: no virtual keyboard, can't press Fruitbox's attract key")
        else:
            mgr.touch("status page")
            fbkeys.press(FB_ATTRACT)
    elif word == "nightly-reboot":
        if mgr.state not in NIGHTLY_OK_STATES:
            log("nightly-reboot skipped: jukebox is %s (in use); the next night tries again" % mgr.state)
        elif busy.is_set():
            log(word, "ignored: already busy")
        else:
            threading.Thread(target=run_service, args=(mgr, word), daemon=True).start()
    elif word in ("reboot", "rebuild", "shutdown"):
        if busy.is_set():
            log(word, "ignored: already busy")
        else:
            threading.Thread(target=run_service, args=(mgr, word), daemon=True).start()


def run_service(mgr, action):
    busy.set()
    try:
        mgr.io.unfreeze("service key " + action)   # never reboot / shut down with Fruitbox paused
        mgr.set("shutdown", action)
        subprocess.run(["sync"])
        if action == "rebuild":
            log("rebuilding the playlists:", UPDATE)
            r = subprocess.run(["runuser", "-u", USER, "--", "bash", UPDATE],
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            for line in (r.stdout or "").splitlines()[-20:]:
                log("  ", line)
            log("update-jukebox.sh finished with code", r.returncode, "- rebooting")
            subprocess.run(["sync"])
            subprocess.run(["systemctl", "reboot"])
        elif action == "reboot":
            log("rebooting")
            subprocess.run(["systemctl", "reboot"])
        elif action == "nightly-reboot":
            write_file(START_ASLEEP_FILE, "nightly-reboot\n")
            subprocess.run(["sync"])
            log("rebooting to load the changed playlists (will start up asleep)")
            subprocess.run(["systemctl", "reboot"])
        elif action == "shutdown":
            log("shutting down")
            subprocess.run(["systemctl", "poweroff"])
    finally:
        busy.clear()


# ---- main loop ------------------------------------------------------------------
def main():
    import evdev   # sudo apt install python3-evdev
    from evdev import ecodes

    install_exit_guard()
    try:
        run(evdev, ecodes)
    finally:
        unfreeze_fruitbox()


def install_exit_guard():
    """Whatever happens to this program (stopped, restarted, crashed), Fruitbox
    must not stay paused."""
    import atexit, signal
    atexit.register(unfreeze_fruitbox)
    signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))   # systemctl stop -> atexit runs


def run(evdev, ecodes):
    service = {}
    for name, what in SERVICE_KEYS.items():
        service[ecodes.ecodes[name]] = what
    fbkeys = FruitboxKeys()
    mgr = Manager(RealIO(fbkeys))
    remove(REQUEST_FILE)           # never act on a request left from before a restart
    log("version", VERSION, "watching for", ", ".join(f"{n} = {w[0]}" for n, w in SERVICE_KEYS.items()))

    first = {}                     # code -> time of the first press
    devices, last_scan = {}, 0
    grabbed = set()                # keyboards held while asleep, so the waking press goes nowhere

    def is_keyboard(d):
        # any real key (not just mouse or touch buttons): the keypad, the macro pad
        return d.name != VIRTUAL_NAME and \
            any(0 < k < 0x100 for k in d.capabilities().get(ecodes.EV_KEY, []))

    def grab_all(on):
        for d in list(devices.values()):
            try:
                if on and d.path not in grabbed:
                    d.grab()
                    grabbed.add(d.path)
                elif not on and d.path in grabbed:
                    d.ungrab()
                    grabbed.discard(d.path)
            except OSError:
                grabbed.discard(d.path)

    last_tick = 0.0
    while True:
        if time.monotonic() - last_scan > 5:          # keyboards plugged in later
            last_scan = time.monotonic()
            for path in evdev.list_devices():
                if path not in devices:
                    try:
                        d = evdev.InputDevice(path)
                        if is_keyboard(d):
                            devices[path] = d
                            log("watching", d.name)
                    except OSError:
                        pass
        if time.monotonic() - last_tick >= 1:
            last_tick = time.monotonic()
            mgr.tick()
            word = take_request()
            if word:
                do_request(mgr, word, fbkeys)
        grab_all(mgr.asleep)
        if not devices:
            time.sleep(1)
            continue
        ready, _, _ = select(list(devices.values()), [], [], 1)
        for d in ready:
            try:
                events = list(d.read())
            except OSError:                            # unplugged
                devices.pop(d.path, None)
                grabbed.discard(d.path)
                continue
            for e in events:
                if e.type != ecodes.EV_KEY or e.value != 1 or not 0 < e.code < 0x100:
                    continue
                name = ecodes.KEY.get(e.code, str(e.code))
                if isinstance(name, list):
                    name = name[0]
                if mgr.asleep:
                    # the keyboards are held, so Fruitbox, the lights and the bass
                    # knob never see this press
                    mgr.touch(name)
                    grab_all(mgr.asleep)
                    continue
                mgr.touch(name)
                if e.code not in service:
                    continue
                label, action = service[e.code]
                now = time.monotonic()
                if busy.is_set():
                    log(label, "ignored: already busy")
                elif now - first.get(e.code, -99) <= CONFIRM_SECONDS:
                    first.pop(e.code, None)
                    log(label, "confirmed")
                    if action == "sleep":
                        threading.Thread(target=mgr.sleep, args=("Pause key",), daemon=True).start()
                    else:
                        threading.Thread(target=run_service, args=(mgr, action), daemon=True).start()
                else:
                    first = {e.code: now}             # a different key cancels the first one
                    log(label, "pressed once - press again within", CONFIRM_SECONDS, "s")


# ---- self test (no Pi needed) -----------------------------------------------------
def shutil_which(name):
    import shutil
    return shutil.which(name)


def selftest():
    global FRUITBOX_FILE, LOG, FRUITBOX_NAME
    import tempfile
    # 1.8: the real files (1.6 read the status box file instead of the skin's state file)
    early = [("reads the skin state file", FRUITBOX_FILE == "/dev/shm/jukebox_state.txt",
              FRUITBOX_FILE, "/dev/shm/jukebox_state.txt"),
             ("volume from the status box file", STATUS_BOX_FILE == "/dev/shm/jukebox_fruitbox.txt",
              STATUS_BOX_FILE, "/dev/shm/jukebox_fruitbox.txt")]
    tmp = tempfile.mkdtemp()
    FRUITBOX_FILE, LOG = os.path.join(tmp, "fb.txt"), os.path.join(tmp, "log.txt")
    t = [1000.0]
    clock = lambda: t[0]

    def fb(playing=False, attract_song=False, attract=False):
        with open(FRUITBOX_FILE, "w") as f:
            f.write(("PLAYING" if playing else "IDLE") + "\n"
                    + ("ATTRACT_SONG" if attract_song else "USER_SONG") + "\n"
                    + ("ATTRACT_ON" if attract else "ATTRACT_OFF") + "\n")

    def step(sec, m):
        for _ in range(int(sec)):
            t[0] += 1
            m.tick()

    class FakeIO:
        """Records what the state machine does, in order; Fruitbox 'paused' is simulated."""
        real = False

        def __init__(self):
            self.ev, self.paused = [], False

        def sleep_keys(self, playing, attract):
            self.ev.append("keys" + (" +attract off" if attract else "") + (" +skip" if playing or attract else ""))

        def settle(self):
            self.ev.append("wait %ds" % SETTLE_SECONDS)

        def volume_nudge(self, when):
            self.ev.append("volume nudge")

        def freeze(self):
            self.ev.append("freeze"); self.paused = True

        def unfreeze(self, why):
            self.ev.append("unfreeze"); self.paused = False

        def fruitbox_paused(self):
            return self.paused

        def screens_off(self):
            self.ev.append("screens off")

        def screens_on(self):
            self.ev.append("screens on")

        def screens_are_on(self):
            return False

        def mark_asleep(self, on):
            pass

        def attract_on(self):
            self.ev.append("attract key")

        def write_mode(self, state):
            pass

        def audio_check(self, when):
            self.ev.append("sound check " + when)

    io = FakeIO()
    m = Manager(io, clock=clock, start_asleep=False)
    checks = list(early)
    def check(what, want):
        checks.append((what, m.state == want, m.state, want))
    def check_ev(what, want):
        got = ", ".join(io.ev)
        checks.append((what, got == want, got, want))
        del io.ev[:]

    check_ev("startup resumes Fruitbox", "unfreeze")

    step(5, m); check("no Fruitbox file yet", "starting")
    fb(); step(1, m); check("Fruitbox up", "idle")
    m.touch("KEY_1"); check("key in idle", "active")
    step(30, m); check("30 s after key", "active")
    step(31, m); check("61 s after key", "idle")
    fb(playing=True); step(1, m); check("song playing", "active")
    step(600, m); check("still playing after 10 min", "active")
    fb(); step(59, m); check("59 s after song ended", "active")
    step(2, m); check("61 s after song ended", "idle")
    step(9 * 60, m); check("9 min idle", "idle")
    del io.ev[:]
    step(61, m); check("10 min idle", "sleep")
    check_ev("sleep order", "keys, wait %ds, freeze, screens off, sound check sleep" % SETTLE_SECONDS)
    step(10, m); check_ev("asleep 10 s: nothing more", "")
    r = m.touch("KEY_EQUAL"); check("knob turn while asleep (%s)" % r, "sleep")
    check_ev("knob turn: Fruitbox stays paused", "")
    r = m.touch("KEY_LEFTCTRL"); check("knob press while asleep (%s)" % r, "active")
    check_ev("wake order", "unfreeze, screens on, volume nudge, sound check wake")
    fb(attract=True, playing=True, attract_song=True); step(1, m); check("attract on", "attract")
    step(3600, m); check("attract after an hour", "attract")
    del io.ev[:]
    m.sleep("Pause key"); check("Pause key in attract", "sleep")
    check_ev("Pause in attract: attract off, skip",
             "keys +attract off +skip, wait %ds, freeze, screens off, sound check sleep" % SETTLE_SECONDS)
    io.paused = False; step(3, m)
    check_ev("asleep, Fruitbox restarted: paused again", "freeze")
    r = m.touch("KEY_5"); check("keypad digit while asleep (%s)" % r, "active")
    check_ev("keypad wake order", "unfreeze, screens on, volume nudge, sound check wake")
    fb(playing=True); step(2, m); check_ev("first song after wake: volume re-applied once", "volume nudge")
    # 1.8: the attract key while asleep wakes it AND turns attract on (it used to only wake)
    fb(); m.sleep("Pause key"); del io.ev[:]
    r = m.touch(FB_ATTRACT); check("attract key while asleep (%s)" % r, "active")
    check_ev("attract key wake: attract pressed after waking",
             "unfreeze, screens on, volume nudge, sound check wake, attract key")
    fb(attract=True, playing=True, attract_song=True); step(1, m); check("attract after attract-key wake", "attract")
    step(15 * 60, m); check("attract-key wake: still attract after 15 min", "attract")
    fb(); step(1, m); m.sleep("Pause key"); del io.ev[:]
    m.touch("KEY_5"); check_ev("other key wake: no attract press", "unfreeze, screens on, volume nudge, sound check wake")
    fb(playing=True); step(2, m); del io.ev[:]
    step(2, m); fb(); step(2, m); fb(playing=True); step(2, m)
    check_ev("second song: no more nudges", "")
    fb(); io.paused = True; step(3, m); check("active, Fruitbox found paused", "active")
    check_ev("active + paused Fruitbox: resumed", "unfreeze")
    m.set("shutdown", "reboot"); step(5, m); check("shutting down stays", "shutdown")

    # the real pause / resume, on a dummy process (never the real Fruitbox)
    real_name = FRUITBOX_NAME
    if os.path.isdir("/proc/self") and shutil_which("sleep"):
        import shutil, signal
        dummy = os.path.join(tmp, "jbtestdummy")
        shutil.copy(shutil_which("sleep"), dummy)
        p = subprocess.Popen([dummy, "60"])
        FRUITBOX_NAME = "jbtestdummy"
        try:
            time.sleep(0.3)
            freeze_fruitbox(); time.sleep(0.2)
            checks.append(("real pause", is_stopped(p.pid), is_stopped(p.pid), True))
            unfreeze_fruitbox(); time.sleep(0.2)
            checks.append(("real resume", not is_stopped(p.pid), is_stopped(p.pid), False))
            # a manager program that pauses it and is then stopped (SIGTERM) must resume it
            child = subprocess.Popen([sys.executable, "-c",
                "import importlib.util as u, os, signal, time\n"
                "s=u.spec_from_file_location('js', %r); m=u.module_from_spec(s); s.loader.exec_module(m)\n"
                "m.FRUITBOX_NAME='jbtestdummy'; m.LOG=%r; m.install_exit_guard(); m.freeze_fruitbox()\n"
                "time.sleep(30)\n" % (os.path.abspath(__file__), LOG)])
            time.sleep(1.0)
            paused_before = is_stopped(p.pid)
            child.send_signal(signal.SIGTERM); child.wait(5); time.sleep(0.2)
            checks.append(("stopped manager resumes Fruitbox", paused_before and not is_stopped(p.pid),
                           "paused=%s then %s" % (paused_before, is_stopped(p.pid)), "paused=True then False"))
        finally:
            FRUITBOX_NAME = real_name
            p.kill()
            p.wait()

    # status page requests
    rq = os.path.join(tmp, "request")
    me = {os.getuid()}
    for what, text, age, owners, want in (("request: sleep taken", "sleep\n", 0, me, "sleep"),
                                          ("request: unknown ignored", "format\n", 0, me, None),
                                          ("request: stale ignored", "wake", 60, me, None),
                                          ("request: other user ignored", "wake", 0, {12345}, None)):
        with open(rq, "w") as f:
            f.write(text)
        got = take_request(rq, time.time() + age, owners)
        checks.append((what, got == want and not os.path.exists(rq), repr(got), repr(want)))
    checks.append(("request: no file", take_request(rq, None, me) is None, "None", "None"))
    with open(rq, "w") as f:
        f.write("nightly-reboot\n")
    got = take_request(rq, time.time(), me)
    checks.append(("request: nightly-reboot taken", got == "nightly-reboot", repr(got), "'nightly-reboot'"))

    # nightly reboot: only while asleep / idle (run_service is not called here)
    global run_service
    real_run_service, ran = run_service, []
    run_service = lambda mgr, action: ran.append(action)
    try:
        for state, want in (("active", []), ("attract", []), ("idle", ["nightly-reboot"]),
                            ("sleep", ["nightly-reboot"])):
            del ran[:]
            m2 = Manager(FakeIO(), clock=clock, start_asleep=False)
            m2.state = state
            do_request(m2, "nightly-reboot")
            time.sleep(0.1)
            checks.append(("nightly-reboot while %s" % state, ran == want, list(ran), want))
    finally:
        run_service = real_run_service

    # start-asleep note: taken once, old ones ignored
    sa = os.path.join(tmp, "start-asleep")
    open(sa, "w").close()
    checks.append(("start-asleep note taken", take_start_asleep(sa) is True and not os.path.exists(sa),
                   os.path.exists(sa), False))
    checks.append(("start-asleep: no note", take_start_asleep(sa) is False, "True", "False"))
    open(sa, "w").close()
    checks.append(("start-asleep: old note ignored", take_start_asleep(sa, time.time() + 3600) is False,
                   "True", "False"))

    # after a nightly reboot: straight from starting to sleep once Fruitbox is up
    os.remove(FRUITBOX_FILE)
    io3 = FakeIO()
    m3 = Manager(io3, clock=clock, start_asleep=True)
    del io3.ev[:]
    step(3, m3)
    checks.append(("start asleep: waits for Fruitbox", m3.state == "starting", m3.state, "starting"))
    fb(); step(1, m3)
    checks.append(("start asleep: Fruitbox up -> sleep", m3.state == "sleep", m3.state, "sleep"))
    got = ", ".join(io3.ev)
    want = "keys, wait %ds, freeze, screens off, sound check sleep" % SETTLE_SECONDS
    checks.append(("start asleep: sleep order", got == want, got, want))
    r = m3.touch("KEY_1")
    checks.append(("start asleep: key wakes (%s)" % r, m3.state == "active", m3.state, "active"))

    # sound routing check
    good_links = ("SDL Application:output_FL\n  |-> jukebox_bass:playback_FL\n"
                  "jukebox_bass.output:output_FL\n  |-> %s:playback_FL\n" % DAC_SINK)
    bad_links = ("SDL Application:output_FL\n  |-> alsa_output.platform-107c706400.hdmi.hdmi-stereo:playback_FL\n"
                 "jukebox_bass.output:output_FL\n  |-> alsa_output.platform-107c701400.hdmi.hdmi-stereo:playback_FL\n"
                 "jukebox_bass:monitor_FL\n  |-> parec:input_FL\n")
    for what, text, want in (("sound routing ok", good_links, 0), ("sound to HDMI caught", bad_links, 2)):
        n = len(audio_problems(parse_links(text)))
        checks.append((what, n == want, "%d problems" % n, "%d problems" % want))

    ok = True
    for what, good, got, want in checks:
        print("%-4s %-38s %s" % ("ok" if good else "FAIL", what, got if good else "%s (wanted %s)" % (got, want)))
        ok &= good
    print("ALL PASSED" if ok else "SOME FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.exit(selftest())
    main()
