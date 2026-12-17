#!/usr/bin/env python3
"""Clap twice to open Lumina, or to talk to her if she is already open.

Audio is checked in memory, 10 ms at a time. Nothing is saved or sent.

`lumina claps on` runs this in the background, `lumina claps off` stops it, and
`lumina claps test` prints claps without opening anything. Options:
       --threshold 0.15   more sensitive (default 0.25; 0.5 is less sensitive)
       --computer         let Lumina read files and run approved commands
"""

import argparse
import fcntl
import os
import shutil
import socket
import subprocess
import sys
import time

import numpy as np

BLOCK_SECONDS = 0.01
QUIET = 0.45  # seconds of quiet needed around a double clap
RATE = 16000
SERVICE = "lumina-clap.service"
JARVIS = os.path.expanduser("~/.local/bin/jarvis")
HERE = os.path.dirname(os.path.abspath(__file__))
LUMINA_VOICE = os.path.join(HERE, "lumina_voice.py")
LUMINA_ORB = os.path.join(HERE, "lumina_orb.py")
DESKTOP_PYTHON = "/usr/bin/python3"  # Ubuntu's own, which can draw windows
MODEL_ARGS = ["-m", "qwen3.5:4b", "--skip-runtime-panel"]


def sounds_like_clap(samples):
    """True for a burst of noise. Speech and knocks have clear tones instead."""
    samples = samples[:512]
    power = np.abs(np.fft.rfft(samples * np.hanning(len(samples)))) ** 2 + 1e-12
    pitch = np.fft.rfftfreq(len(samples), 1 / RATE)
    middle = power[(pitch > 300) & (pitch < 6000)]
    flatness = np.exp(np.log(middle).mean()) / middle.mean()
    return flatness > 0.04 and power[pitch > 1000].sum() > 0.1 * power.sum()


class DoubleClap:
    """Spot exactly two claps: short, sharp, loud, noise-like and on their own.

    Typing and footsteps come in longer runs, so there must be a moment of
    quiet before the first clap and after the second.
    """

    def __init__(self, threshold=0.25, min_gap=0.15, max_gap=0.8, max_length=0.12):
        self.threshold = threshold
        self.min_gap = min_gap
        self.max_gap = max_gap
        self.max_length = max_length
        self.now = 0.0
        self.noise = 0.01  # running estimate of the background level
        self.before = np.zeros(int(RATE * BLOCK_SECONDS))
        self.sound = []  # blocks of the loud sound being heard, if any
        self.peak = 0.0
        self.start = 0.0
        self.last_clap = None
        self.last_peak = 0.0
        self.sharp = [-9.0]  # when there were recent sounds of any kind
        self.alone = False  # was it quiet before the first clap?
        self.waiting = None  # time of a double clap that may still be a longer run

    def feed(self, block):
        """Take one block of samples (-1..1). Return None, 'clap' or 'double'."""
        self.now += BLOCK_SECONDS
        level = float(np.max(np.abs(block))) if len(block) else 0.0

        # A quarter of the clap's loudness is enough to count as another sound.
        if self.waiting and self.now - self.waiting > 0.15:
            if level > max(0.25 * self.last_peak, 6 * self.noise):
                self.waiting = self.last_clap = None
            elif self.now - self.waiting > QUIET:
                self.waiting = None
                return "double"
        sharp = level > max(0.25 * self.threshold, 6 * self.noise)
        # The last few blocks are the start of this same sound.
        quiet_before = not any(
            0.05 < self.now - moment < QUIET for moment in self.sharp)
        self.sharp = [m for m in self.sharp if self.now - m < QUIET]
        if sharp:
            self.sharp.append(self.now)

        if not self.sound:
            if level >= self.threshold and level >= 6 * self.noise:
                self.quiet_before = quiet_before
                self.start, self.peak = self.now, level
                self.sound = [self.before, block]
            else:
                self.noise = 0.98 * self.noise + 0.02 * level
            self.before = block
            return None

        self.before = block
        self.sound.append(block)
        self.peak = max(self.peak, level)
        if level > 0.3 * self.peak or len(self.sound) < 5:
            return None  # still loud, or too little heard to judge

        length = self.now - self.start
        sound, self.sound = np.concatenate(self.sound), []
        if length > self.max_length or not sounds_like_clap(sound):
            self.last_clap = None  # speech, music, a knock: not a clap
            return None

        previous, self.last_clap = self.last_clap, self.start
        if previous is None or self.start - previous > self.max_gap:
            self.alone = self.quiet_before
        similar = 0.25 < self.peak / (self.last_peak or self.peak) < 4
        self.last_peak = self.peak
        if (previous is not None and similar and self.alone
                and self.min_gap <= self.start - previous <= self.max_gap):
            self.last_clap, self.alone = None, False
            self.waiting = self.start  # unless a third one follows
        return "clap"


def orb_works():
    check = ("import cairo, gi; gi.require_version('Gtk', '3.0'); "
             "from gi.repository import Gtk")
    return subprocess.run([DESKTOP_PYTHON, "-c", check],
                          stderr=subprocess.DEVNULL).returncode == 0


def open_command(computer=False):
    """Return the command that opens Lumina: the orb, or else a terminal."""
    if orb_works():
        extra = ["--computer"] if computer else []
        return [DESKTOP_PYTHON, LUMINA_ORB, "--listen", *extra]
    return terminal_command(computer)


def terminal_command(computer=False):
    """Return the command that opens Lumina in a new terminal window."""
    lumina = [sys.executable, LUMINA_VOICE, "--listen", *MODEL_ARGS]
    if computer:
        lumina.append("--computer")
    if shutil.which("gnome-terminal"):
        return ["gnome-terminal", "--", *lumina]
    if shutil.which("konsole"):
        return ["konsole", "--nofork", "-e", *lumina]
    if shutil.which("x-terminal-emulator"):
        return ["x-terminal-emulator", "-e", *lumina]
    sys.exit("No supported terminal found (gnome-terminal, konsole).")


def microphone():
    """Yield 10 ms blocks from the default microphone, reconnecting if it drops."""
    size = int(RATE * BLOCK_SECONDS) * 2
    while True:
        recorder = subprocess.Popen(
            ["parec", "--raw", "--format=s16le", "--channels=1", f"--rate={RATE}",
             "--latency-msec=20", "--client-name=Lumina clap detector"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
        try:
            while len(data := recorder.stdout.read(size)) == size:
                yield np.frombuffer(data, "<i2") / 32768.0
        finally:
            recorder.kill()
            recorder.wait()
        time.sleep(3)  # sound system restarting, for example


def listen_for_double_clap(detector, test):
    """Block until a double clap. In test mode, print claps and never return."""
    blocks = microphone()
    try:
        for block in blocks:
            heard = detector.feed(block)
            if test and heard:
                print("DOUBLE CLAP" if heard == "double" else
                      f"clap (loudness {detector.peak:.2f})", flush=True)
            elif heard == "double":
                return
    finally:
        blocks.close()


def lumina_is_open():
    """True if a Lumina window is already running."""
    # Only the running program itself, not an editor with the file open.
    python = r"^[^ ]*python[0-9.]* "
    pattern = rf"{python}[^ ]*lumina_voice\.py|{python}[^ ]*bin/jarvis chat"
    return subprocess.run(["pgrep", "-f", pattern],
                          stdout=subprocess.DEVNULL).returncode == 0


def wake_open_lumina():
    """Tell an open lumina_voice.py to listen. False if none is reachable."""
    folder = os.environ.get("XDG_RUNTIME_DIR") or os.path.expanduser("~")
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        try:
            sock.sendto(b"clap", os.path.join(folder, "lumina.sock"))
        except OSError:
            return False
    return True


def only_one_copy():
    """Exit if another detector is already listening."""
    folder = os.environ.get("XDG_RUNTIME_DIR") or os.path.expanduser("~")
    lock = open(os.path.join(folder, "lumina-clap.lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit("The clap detector is already running.")
    return lock


def systemctl(*args, check=True):
    return subprocess.run(["systemctl", "--user", *args], check=check)


def service_path():
    return os.path.expanduser(f"~/.config/systemd/user/{SERVICE}")


def install(threshold, computer):
    """Run in the background now and after every login."""
    command = open_command(computer)  # stops here if nothing can be opened
    os.makedirs(os.path.dirname(service_path()), exist_ok=True)
    extra = " --computer" if computer else ""
    with open(service_path(), "w") as unit:
        unit.write(f"""[Unit]
Description=Open Lumina with a double clap
PartOf=graphical-session.target
After=graphical-session.target

[Service]
ExecStart="{sys.executable}" "{os.path.abspath(__file__)}" --threshold {threshold}{extra}
Restart=on-failure
KillMode=process
RestartSec=5

[Install]
WantedBy=graphical-session.target
""")
    systemctl("daemon-reload")
    systemctl("enable", SERVICE)
    systemctl("restart", SERVICE)
    print("Done. Clap twice to open",
          "Lumina," if LUMINA_ORB in command else "Lumina in a terminal,",
          "now and after every login.")


def uninstall():
    systemctl("disable", "--now", SERVICE, check=False)
    if os.path.exists(service_path()):
        os.remove(service_path())
    systemctl("daemon-reload", check=False)
    print("Removed. The clap detector is off.")


def main():
    parser = argparse.ArgumentParser(description="Clap twice to open Lumina.")
    parser.add_argument("--threshold", type=float, default=0.25)
    parser.add_argument("--test", action="store_true")
    parser.add_argument("--computer", action="store_true")
    parser.add_argument("--install", action="store_true")
    parser.add_argument("--uninstall", action="store_true")
    args = parser.parse_args()

    if args.uninstall:
        return uninstall()
    if not shutil.which("parec"):
        sys.exit("Missing a sound tool. Run: sudo apt install pulseaudio-utils")
    if not args.test and not os.path.exists(JARVIS):
        sys.exit(f"OpenJarvis not found at {JARVIS}")
    if args.install:
        return install(args.threshold, args.computer)

    command = None if args.test else open_command(args.computer)
    lock = None if args.test else only_one_copy()  # noqa: F841 (held while running)

    print("Listening. Clap twice. Ctrl+C stops.", flush=True)
    window, opened = None, 0.0
    try:
        while True:
            listen_for_double_clap(DoubleClap(args.threshold), args.test)
            if wake_open_lumina():
                print("Lumina is open: told her to listen.", flush=True)
            elif lumina_is_open() or (window and window.poll() is None
                                      and time.time() - opened < 10):
                print("Lumina is still starting.", flush=True)
            else:
                print("Opening Lumina...", flush=True)
                window = subprocess.Popen(command, stdin=subprocess.DEVNULL)
                opened = time.time()
            time.sleep(1)
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
