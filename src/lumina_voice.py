#!/usr/bin/env python3
"""Lumina's ears and voice: the part that listens, talks and can be interrupted.

Starts OpenJarvis's `jarvis chat --voice` with a few changes, made only while
this runs. Your OpenJarvis files are not changed.

Started by the orb, or by `lumina terminal`. Options:
       --listen           beep and listen right away, without pressing Enter
       --computer         let Lumina read files and run commands you approve
       --hands-free       also listen again after every reply
       --lead 1.0         longer silence before replies (default 0.6 seconds)
       --sensitivity 5    easier to interrupt (default 4; 3 is harder)
       --headphones       skip echo removal (only with headphones on)
       --no-interrupt     turn off interrupting by voice

Say "stop" or "never mind" to make her wait, or "goodbye" to close her.
"""

import argparse
import ast
import atexit
import collections
import contextlib
import difflib
import glob
import io
import json
import os
import queue
import re
import select
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time

RATE = 16000
BLOCK = 512  # 32 ms, the size the speech detector expects
WINDOW = 16  # blocks the speech detector looks at (about 0.5 s)
RECENT = 12  # blocks that must be mostly speech to interrupt (about 0.4 s)
NEEDED = 9
OWN_VOICE = 0.3  # similarity above which a sound is Lumina's own echo
os.environ["CUDA_VISIBLE_DEVICES"] = ""  # leave the GPU to the chat model
MIC, SPEAKER = "lumina_mic", "lumina_speaker"


# ---- echo removal (PulseAudio / PipeWire) ---------------------------------


def pactl(*args):
    return subprocess.run(["pactl", *args], capture_output=True, text=True, timeout=10)


def start_echo_removal():
    """Create a private mic/speaker pair that filters out Lumina's own voice."""
    if not shutil.which("pactl"):
        return False
    for line in pactl("list", "short", "modules").stdout.splitlines():
        if f"source_name={MIC}" in line:  # left over from a crash
            pactl("unload-module", line.split()[0])
    defaults = {kind: pactl(f"get-default-{kind}").stdout.strip()
                for kind in ("sink", "source")}
    loaded = pactl(
        "load-module", "module-echo-cancel", "aec_method=webrtc",
        f"source_name={MIC}", f"sink_name={SPEAKER}",
        'aec_args="analog_gain_control=0 digital_gain_control=0"',
    )
    module = loaded.stdout.strip()
    if loaded.returncode or not module.isdigit():
        return False
    atexit.register(pactl, "unload-module", module)
    for kind, name in defaults.items():  # other apps keep their usual devices
        if name and pactl(f"get-default-{kind}").stdout.strip() != name:
            pactl(f"set-default-{kind}", name)
    # Only this program uses the private pair.
    os.environ["PULSE_SOURCE"] = MIC
    os.environ["PULSE_SINK"] = SPEAKER
    return True


# ---- listening while Lumina speaks ----------------------------------------


class Listener:
    """Watches the microphone and sets `heard` when someone talks."""

    def __init__(self, sensitivity=4.0):
        from faster_whisper.vad import get_vad_model

        self.vad = get_vad_model()
        # Higher sensitivity: quieter sound, and less of it, counts as speech.
        self.min_level = 0.01 / sensitivity
        self.needed = max(4, round(NEEDED - 1.5 * (sensitivity - 2)))
        self.likely = min(0.5, 0.65 - 0.075 * sensitivity)
        self.heard = threading.Event()
        self.played = collections.deque(maxlen=3)  # (start time, sound) pairs
        self._done = threading.Event()
        self._blocks = collections.deque(maxlen=WINDOW)
        self._check = None  # sound collected while double-checking
        self._thread = None

    def playing(self, data, rate):
        """Remember what Lumina is saying, to recognise it in the microphone."""
        import numpy as np

        times = np.arange(0, len(data), rate / RATE)
        sound = np.interp(times, np.arange(len(data)), data)
        self.played.append((time.monotonic(), sound))

    def is_own_voice(self, blocks):
        """True if the microphone is mostly hearing what Lumina just played."""
        import numpy as np

        heard = np.diff(np.concatenate(blocks))  # diff: ignore low rumble
        span = len(heard) + RATE  # allow up to 1 s of delay
        now, recent = time.monotonic(), np.zeros(span + 1)
        for start, sound in list(self.played):
            first = int((start - now) * RATE) + len(recent)
            a, b = max(first, 0), min(first + len(sound), len(recent))
            if a < b:
                recent[a:b] = sound[a - first:b - first]
        recent = np.diff(recent)
        size = 1 << (len(recent) + len(heard)).bit_length()
        match = np.fft.irfft(
            np.fft.rfft(recent, size) * np.conj(np.fft.rfft(heard, size)), size
        )[: len(recent) - len(heard) + 1]
        energy = np.cumsum(np.concatenate([[0.0], recent**2]))
        energy = energy[len(heard):] - energy[: len(energy) - len(heard)]
        scale = np.sqrt(energy * np.sum(heard**2)) + 1e-6
        return float(np.max(np.abs(match) / scale)) > OWN_VOICE

    def is_speech(self, blocks):
        import numpy as np

        levels = [float(np.sqrt(np.mean(b * b))) for b in blocks[-RECENT:]]
        if sum(level > self.min_level for level in levels) < self.needed:
            return False
        probability = self.vad(np.concatenate(blocks)).reshape(-1)[-RECENT:]
        return int((probability > self.likely).sum()) >= self.needed

    def _run(self):
        try:
            for block in microphone(self._done.is_set):
                self._blocks.append(block)
                if self._check is not None:
                    self._check.append(block)
                    continue
                blocks = list(self._blocks)
                if (len(blocks) == WINDOW and not self.heard.is_set()
                        and self.is_speech(blocks) and not self.is_own_voice(blocks)):
                    self.heard.set()
        except Exception as exc:
            print(f"(Can't listen while speaking: {exc})", file=sys.stderr)

    def really_talking(self):
        """Call with Lumina paused: is someone still talking now that she's quiet?

        A creak, cough or keystroke is over by now, and her own voice can't
        confuse the speech detector. Returns what was said so far, or None.
        """
        import numpy as np

        self._check, tail, look = [], 5, 26  # skip 0.15 s of echo, then up to 0.8 s
        give_up = time.monotonic() + 2
        result = None
        while time.monotonic() < give_up:
            heard = list(self._check)[tail:]
            if len(heard) >= WINDOW and len(heard) % 2 == 0:
                levels = np.array([np.sqrt(np.mean(b * b)) for b in heard])
                speech = self.vad(np.concatenate(heard)).reshape(-1)
                if int(((speech > self.likely + 0.1) & (levels > self.min_level)).sum()
                       ) >= self.needed - 1:
                    result = heard
                    break
            if len(heard) >= look:
                break
            time.sleep(0.01)
        self._blocks.clear()
        self._check = None
        self.heard.clear()
        return result

    def __enter__(self):
        self.heard.clear()
        self._done.clear()
        self._blocks.clear()
        self._check = None
        self.played.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *_):
        self._done.set()
        self._thread.join(timeout=2)


class Face:
    """Tells a window (lumina_orb.py) what is happening, and takes its clicks.

    In a terminal there is no window, and send() does nothing.
    """

    def __init__(self):
        self.out = None
        self.state = "starting"
        self.orders = queue.Queue()

    def connect(self):
        """Use stdin/stdout for the window and move all normal output to a log."""
        self.out = os.fdopen(os.dup(1), "w", buffering=1)
        folder = os.environ.get("OPENJARVIS_HOME") or os.path.expanduser(
            "~/.openjarvis")
        log = open(os.path.join(folder, "lumina.log"), "w", buffering=1)
        os.dup2(log.fileno(), 1)
        os.dup2(log.fileno(), 2)
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for line in sys.stdin:
            try:
                order = json.loads(line)
            except ValueError:
                continue
            if order.get("do") == "stop" and self.state == "thinking":
                os.kill(os.getpid(), signal.SIGINT)  # same as Ctrl+C
            else:
                self.orders.put(order)
        self.orders.put({"do": "quit"})  # the window is gone

    def send(self, **event):
        if "state" in event:
            self.state = event["state"]
        if self.out:
            with contextlib.suppress(OSError, ValueError):
                self.out.write(json.dumps(event) + "\n")

    def next_order(self):
        with contextlib.suppress(queue.Empty):
            return self.orders.get_nowait()
        return {}

    def forget_orders(self):
        """Drop old clicks, but never a request to quit."""
        kept = []
        while order := self.next_order():
            if order.get("do") in ("quit", "text"):
                kept.append(order)
        for order in kept:
            self.orders.put(order)


FACE = Face()


class Claps:
    """Receives double claps from lumina_clap.py over a private local socket."""

    def __init__(self):
        self.heard = threading.Event()
        folder = os.environ.get("XDG_RUNTIME_DIR") or os.path.expanduser("~")
        self.path = os.path.join(folder, "lumina.sock")
        try:
            if os.path.exists(self.path):
                os.remove(self.path)
            self.socket = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
            self.socket.bind(self.path)
            os.chmod(self.path, 0o600)
        except OSError as exc:
            print(f"(Claps won't reach this window: {exc})", file=sys.stderr)
            return
        threading.Thread(target=self._receive, daemon=True).start()

    def _receive(self):
        while True:
            self.socket.recv(16)
            self.heard.set()


class Player:
    """Plays one piece of speech and can be stopped at any moment.

    Uses `pacat` (part of Ubuntu's sound tools). The audio library OpenJarvis uses
    by default can drop sound on Linux, often at the start of a reply.
    """

    def __init__(self, data, rate):
        import numpy as np

        self.process = None
        if not shutil.which("pacat"):
            import sounddevice as sd

            self.sd = sd
            sd.play(data, rate, latency=0.2)
            return
        samples = (np.clip(data, -1, 1) * 32767).astype("<i2").tobytes()
        self.process = subprocess.Popen(
            ["pacat", "--playback", "--raw", "--format=s16le", "--channels=1",
             f"--rate={rate}", "--latency-msec=100", "--client-name=Lumina"],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        threading.Thread(target=self._send, args=(samples,), daemon=True).start()

    def _send(self, samples):
        try:
            self.process.stdin.write(samples)
            self.process.stdin.close()
        except OSError:
            pass  # stopped early

    def playing(self):
        if self.process:
            return self.process.poll() is None
        return self.sd.get_stream().active

    def stop(self):
        if not self.process:
            self.sd.stop()
        elif self.process.poll() is None:
            self.process.kill()
            self.process.wait()


class Interrupted(BaseException):
    """Raised inside playback when the person starts talking."""


# ---- changes to the running OpenJarvis ----------------------------------------


COMPUTER_OPTIONS = ["--agent", "orchestrator",
                    "--tools", "shell_exec,file_read,file_write,think"]


def desktop_apps():
    """Names of the commands that open a window, from the installed app menu."""
    folders = (os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share").split(":")
    folders += [os.path.expanduser("~/.local/share"), "/var/lib/snapd/desktop"]
    names = set()
    for folder in folders:
        for path in glob.glob(os.path.join(folder, "applications", "*.desktop")):
            with contextlib.suppress(OSError, ValueError):
                with open(path, errors="replace") as file:
                    entry = file.read()
                start = re.search(r"^Exec=(.+)$", entry, re.M)
                if start and not re.search(r"^Terminal=true", entry, re.M | re.I):
                    words = [word for word in shlex.split(start[1]) if "=" not in word]
                    words = words[1:] if words[:1] == ["env"] else words
                    names.add(os.path.basename(words[0]))
    # These also run things that aren't apps.
    return names - {"sh", "bash", "env", "python", "python3", "java", "flatpak", "snap",
                    "sudo", "pkexec", "gnome-terminal"}


def opens_window(command, apps):
    """True if the whole command just starts one desktop app."""
    if re.search(r"[|;&<>`$()\n]", command):
        return False
    with contextlib.suppress(ValueError):
        words = shlex.split(command)
        return bool(words) and os.path.basename(words[0]) in apps
    return False


def desktop_folder():
    """The desktop folder's real path, which has another name in some languages."""
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        found = subprocess.run(["xdg-user-dir", "DESKTOP"], capture_output=True,
                               text=True, timeout=5).stdout.strip()
        if found and os.path.isdir(found):
            return found
    return os.path.expanduser("~/Desktop")


def full_path(path):
    """Where a file the model names will really go."""
    path = os.path.expanduser(str(path or "").strip())
    if path and not os.path.isabs(path):
        path = os.path.join(desktop_folder(), path)
    return os.path.normpath(path) if path else ""


def save_new_files_only():
    """Let OpenJarvis's file_write save new files, with approval, and nothing else.

    On its own it overwrites files without asking. Here it always asks, never
    replaces or adds to an existing file, and understands ~ and plain names.
    """
    import dataclasses

    from openjarvis.core.types import ToolResult
    from openjarvis.tools.file_write import FileWriteTool

    tool = FileWriteTool
    original_spec, original_execute = tool.spec.fget, tool.execute
    desktop, home = desktop_folder(), os.path.expanduser("~")

    def spec(self):
        original = original_spec(self)
        return dataclasses.replace(
            original, requires_confirmation=True,
            description=(
                "Save text as a NEW file, for example an essay or notes. The user "
                f"approves it first. Their home folder is {home} and their desktop "
                f"is {desktop}. A plain file name goes on the desktop. For a PDF, end "
                "the name with .pdf and write the content as plain text or simple "
                "Markdown: it is turned into a real PDF. Otherwise use .txt or .md. "
                "Existing files are never replaced: pick a new name if one exists."))

    def execute(self, **params):
        path = full_path(params.get("path"))
        if path and os.path.lexists(path):
            return ToolResult(tool_name="file_write", success=False, content=(
                f"Not saved: {path} already exists, and existing files are never "
                "replaced. Ask the user for another name."))
        params.update(path=path, mode="write")
        if path.lower().endswith(".pdf"):
            return save_pdf(self, path, str(params.get("content") or ""))
        result = original_execute(self, **params)
        if result.success:
            return dataclasses.replace(
                result, content=f"The file was saved as {path}. Tell the user it is done.")
        return dataclasses.replace(result, content="Not saved: " + result.content)

    tool.spec = property(spec)
    tool.execute = execute


def save_pdf(tool, path, text):
    """Make a real PDF with lumina_pdf.py, after the same checks file_write makes."""
    from pathlib import Path

    from openjarvis.core.types import ToolResult
    from openjarvis.security.file_policy import is_sensitive_file

    def answer(ok, text):
        return ToolResult(tool_name="file_write", success=ok, content=text)

    if is_sensitive_file(Path(path)) or not tool._is_path_allowed(Path(path)):
        return answer(False, f"Not saved: {path} is not allowed.")
    if not os.path.isdir(os.path.dirname(path)):
        return answer(False, f"Not saved: the folder {os.path.dirname(path)} doesn't exist.")
    maker = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lumina_pdf.py")
    try:
        done = subprocess.run(["/usr/bin/python3", maker, path], input=text, text=True,
                              capture_output=True, timeout=120)
    except (OSError, subprocess.SubprocessError) as problem:
        return answer(False, f"Not saved: the PDF couldn't be made ({problem}).")
    if done.returncode:
        return answer(False, f"Not saved: {done.stderr.strip() or 'the PDF failed'}")
    return answer(True, f"The PDF was saved as {path}. Tell the user it is done.")


def describe_result(result):
    """Say plainly whether a command worked. OpenJarvis leaves that out."""
    import dataclasses

    code = (result.metadata or {}).get("returncode")
    if code is None or code == -1:
        return result  # not run, or timed out: already explained in words
    if code == 0 and result.content == "(no output)":
        text = ("The command worked. It printed nothing, which is normal when opening "
                "an app or file. Tell the user it is done.")
    elif code == 0:
        text = "The command worked. Its output, which may include harmless warnings:\n" + result.content
    else:
        text = f"The command failed with exit code {code}. Output:\n{result.content}"
    return dataclasses.replace(result, content=text)


def allow_desktop_apps():
    """Let approved commands open windows, and ask for approval clearly.

    OpenJarvis normally hides the desktop's settings from commands, so apps
    can't open. Every command still needs a typed "y".
    """
    import dataclasses

    import numpy as np

    from openjarvis.cli import chat_cmd
    from openjarvis.tools import shell_exec

    shell_exec._BASE_ENV_KEYS += (
        "DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "XDG_RUNTIME_DIR",
        "XDG_CURRENT_DESKTOP", "XDG_DATA_DIRS", "XDG_SESSION_TYPE",
        "DBUS_SESSION_BUS_ADDRESS",
    )
    tool = shell_exec.ShellExecTool
    original_spec = tool.spec.fget

    def spec(self):
        original = original_spec(self)
        return dataclasses.replace(original, description=(
            original.description
            + " This is the user's Linux desktop. To open an app, file or website,"
            " use: setsid -f xdg-open TARGET or setsid -f APP, with output sent"
            " to /dev/null, so that it stays open."
        ))

    tool.spec = property(spec)

    original_execute, original_run = tool.execute, shell_exec._run_shell
    apps = desktop_apps()

    def execute(self, **params):
        return describe_result(original_execute(self, **params))

    def run_shell(command, timeout, cwd, env):
        """Start an app without waiting for its window to be closed.

        OpenJarvis would wait 30 seconds, then close the app and report a failure.
        """
        if not opens_window(command, apps):
            return original_run(command, timeout, cwd, env)
        with tempfile.TemporaryFile() as output:
            app = subprocess.Popen(command, shell=True, cwd=cwd, env=env,
                                   stdin=subprocess.DEVNULL, stdout=output,
                                   stderr=output, start_new_session=True)
            try:
                code = app.wait(timeout=4)
            except subprocess.TimeoutExpired:
                return subprocess.CompletedProcess(
                    command, 0, "The app is open and still running.", "")
            output.seek(0)
            text = output.read(20000).decode(errors="replace")
            return subprocess.CompletedProcess(command, code, "", text)

    tool.execute = execute
    shell_exec._run_shell = run_shell
    save_new_files_only()

    def two_tones():
        rate = 24000
        t = np.arange(int(0.12 * rate)) / rate
        tone = 0.25 * np.sin(2 * np.pi * 600 * t) * np.sin(np.pi * t / t[-1])
        Player(np.concatenate([np.zeros(int(0.3 * rate)), tone, tone]), rate)

    def ask(prompt=""):  # chat_cmd only uses input() here to approve commands
        two_tones()
        return input("\nType y to allow, or press Enter to refuse: ")

    def ask_in_window(prompt):
        """Show the exact request in the window and wait for a click."""
        FACE.forget_orders()
        FACE.send(state="asking", ask=readable_request(prompt))
        two_tones()
        while True:
            order = FACE.next_order()
            if order.get("do") in ("allow", "refuse", "quit"):
                if order["do"] == "quit":
                    FACE.orders.put(order)
                FACE.send(state="thinking")
                return order["do"] == "allow"
            time.sleep(0.05)

    chat_cmd.input = ask
    if FACE.out:
        from openjarvis.tools._stubs import ToolExecutor

        original_init = ToolExecutor.__init__

        def init(self, *args, **kwargs):
            original_init(self, *args, **kwargs)
            if self._confirm_callback is not None:
                self._confirm_callback = ask_in_window

        ToolExecutor.__init__ = init


def save_request(details):
    """Describe a file Lumina wants to save: where, how long, and how it starts."""
    path, text = full_path(details.get("path")), str(details.get("content", ""))
    if os.path.lexists(path):
        return (f"Save a file as\n{path}\n\nA file with that name already exists. "
                "Lumina won't replace it, so this will do nothing.")
    start = text[:400].rstrip() + ("\n..." if len(text) > 400 else "")
    words = len(text.split())
    kind = "PDF" if path.lower().endswith(".pdf") else "file"
    return f"Save a new {kind} as\n{path}\n\n{words:,} words, starting:\n{start}"


def readable_request(prompt):
    """Turn OpenJarvis's approval text into the plain command, with nothing hidden."""
    found = re.fullmatch(
        r"Allow execution of tool '([^']*)' with args (\{.*\})\?", prompt, re.S)
    if found:
        with contextlib.suppress(ValueError, SyntaxError):
            details = ast.literal_eval(found[2])
            if found[1] == "file_write" and "content" in details:
                return save_request(details)
            if found[1] == "shell_exec" and "command" in details:
                command = str(details.pop("command"))
                extra = [f"{key}: {value}" for key, value in details.items()]
                return "\n".join([command, *extra])
    return prompt


def speakable(text):
    """Remove formatting that would be read out, such as the * in **bold**."""
    text = re.sub(r"```.*?(```|$)", "\nThe code is on your screen.\n", text, flags=re.S)
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", text)  # links: keep the words
    text = re.sub(r"https?://\S+", "the link on your screen", text)
    text = re.sub(r"^\s*([-*_]\s*){3,}$", "", text, flags=re.M)  # divider lines
    text = re.sub(r"^\s*\|?[\s:|-]*-{2,}[\s:|-]*$", "", text, flags=re.M)
    text = re.sub(r"^\s*(#{1,6}|>|[-*+\u2022])\s+", "", text, flags=re.M)
    text = re.sub(r"(?<=\d)\s*\*\s*(?=\d)", " times ", text)  # 3 * 4
    text = re.sub(r"[*`~|]+", " ", text)
    text = re.sub(r"(?<!\w)_+|_+(?!\w)", "", text)  # _italic_, but keep ros2_ws
    text = re.sub("[\u2190-\u2bff\ufe0f\u200d\U0001f000-\U0001faff]", " ", text)
    # A line without an ending would run into the next one.
    text = re.sub(r"(?<=[^\s.!?:;,])[ \t]*\n+", ".\n", text.strip())
    text = re.sub(r"\s+([.,!?;:])", r"\1", re.sub(r"\s+", " ", text))
    return text.strip() or "The answer is on your screen."


def beep(lead):
    import numpy as np

    rate = 24000
    t = np.arange(int(0.18 * rate)) / rate
    tone = 0.25 * np.sin(2 * np.pi * 880 * t) * np.sin(np.pi * t / t[-1])
    player = Player(np.concatenate([np.zeros(int(lead * rate)), tone]), rate)
    while player.playing():
        time.sleep(0.02)


def microphone(stop):
    """Yield 32 ms of sound at a time until `stop` is set."""
    import numpy as np

    recorder = subprocess.Popen(
        ["parec", "--raw", "--format=s16le", "--channels=1", f"--rate={RATE}",
         "--latency-msec=30", "--client-name=Lumina"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    )
    try:
        while not stop() and len(data := recorder.stdout.read(BLOCK * 2)) == BLOCK * 2:
            yield np.frombuffer(data, "<i2").astype("float32") / 32768.0
    finally:
        recorder.kill()
        recorder.wait()


def record_speech(stop, wait=8.0, pause=1.0, longest=30.0, start=()):
    """Record one spoken sentence. Returns the sound, or None if nobody spoke.

    Uses the speech detector rather than loudness, so background noise
    neither starts a recording nor keeps it going. `start` is sound that was
    already heard, when you began by talking over Lumina.
    """
    import numpy as np
    from faster_whisper.vad import get_vad_model

    vad = get_vad_model()
    blocks, spoken, last_speech, first_speech = list(start), 0, len(start), None
    if start:
        spoken, first_speech = 8, 0
    for block in microphone(stop):
        blocks.append(block)
        FACE.send(level=round(min(1.0, float(np.sqrt(np.mean(block**2))) * 12), 2))
        count = len(blocks)
        if count >= WINDOW and count % 4 == 0:
            speech = vad(np.concatenate(blocks[-WINDOW:])).reshape(-1)[-4:] > 0.5
            spoken += int(speech.sum())
            if speech.any():
                last_speech = count
                if first_speech is None:
                    first_speech = count
        seconds = count * BLOCK / RATE
        if spoken < 8:  # about a quarter of a second of real speech
            if seconds > wait:
                return None
        elif (count - last_speech) * BLOCK / RATE > pause or seconds > longest:
            break
    if spoken < 8 or stop():
        return None
    return np.concatenate(blocks[max(0, first_speech - WINDOW):])


LAST_REPLY = ""
PAUSE_WORDS = {"stop", "stop it", "stop listening", "stop talking", "be quiet", "quiet",
               "never mind", "nevermind", "cancel", "nothing", "go to sleep"}
# Ways of asking Lumina to close. Only the whole request counts, so "close the
# file" or "shut down my computer" never close her.
QUIT_WORDS = {
    "exit", "quit", "close", "leave", "dismiss", "go away", "go to sleep now",
    "goodbye", "good bye", "bye", "bye bye", "see you", "see you later", "see ya",
    "good night", "that's all", "that is all", "that's it", "i'm done", "we're done",
    "close yourself", "close down", "close you", "close the orb", "close the app",
    "close this app", "quit yourself", "exit yourself", "shut down", "shut yourself down",
    "shut yourself off", "shut off", "turn off", "turn yourself off", "switch off",
    "switch yourself off", "power off", "log off", "sign off",
}
POLITE = ("you can", "can you", "could you", "would you", "will you", "please",
          "i want you to", "i'd like you to", "go ahead and", "just", "now", "for now",
          "for today", "thanks", "thank you", "and", "then", "okay", "alright", "yes",
          "you may", "time to", "it's time to", "let's", "we can")
NOISE_WORDS = {"", "you", "thank you", "thanks for watching", "thank you for watching",
               "thank you very much"}  # what Whisper writes for silence or noise


def plain(text):
    words = re.sub(r"[^\w\s']", " ", text.lower()).split()
    names = {"lumina", "jarvis", "hey", "ok", "okay", "please"}
    return " ".join(word for word in words if word not in names)


def wants_to_close(text):
    """True if the whole request means: close Lumina."""
    words = " " + plain(text) + " "
    for polite in sorted(POLITE, key=len, reverse=True):
        words = words.replace(f" {polite} ", " ")
    return " ".join(words.split()) in QUIT_WORDS


def echo_of_reply(text):
    """True if the microphone picked up Lumina's own last reply."""
    said, reply = plain(text).split(), plain(LAST_REPLY).split()
    if len(said) < 3 or not reply:
        return False
    blocks = difflib.SequenceMatcher(None, said, reply, False).get_matching_blocks()
    return sum(block.size for block in blocks if block.size > 1) >= 0.75 * len(said)


def listen_now(console, session, lead, with_beep=True, start=()):
    """Record and transcribe without waiting for Enter.

    Recording starts before the speech model has finished loading, so the
    first thing you say isn't lost while Lumina is still starting up.
    """
    import soundfile as sf

    if with_beep:
        beep(lead)
    FACE.forget_orders()
    FACE.send(state="listening")
    console.print("[bold cyan]Listening... (speak now)[/bold cyan]")
    stopped = []

    def stop():
        order = FACE.next_order()
        if order.get("do") in ("quit", "text"):
            FACE.orders.put(order)  # handled at the prompt
        if order:
            stopped.append(order)
        return bool(stopped)

    audio = record_speech(stop, start=start)
    if audio is None:
        console.print("[dim]Nothing heard.[/dim]")
        return None
    FACE.send(state="transcribing")
    console.print("[dim]Transcribing...[/dim]")
    backend = session.get_stt_backend()
    if backend is None:
        raise RuntimeError("no speech-to-text backend available")
    wav = io.BytesIO()
    sf.write(wav, audio, RATE, format="WAV", subtype="PCM_16")
    text = backend.transcribe(
        wav.getvalue(), format="wav", language=session.get_stt_language()
    ).text.strip()

    words = plain(text)
    if wants_to_close(text):
        return text  # read_voice_input says goodbye and closes
    if words in PAUSE_WORDS or words in NOISE_WORDS or echo_of_reply(text):
        console.print(f"[dim](Heard \"{_safe(text)}\". Waiting.)[/dim]")
        return None
    console.print(f"[bold]You (voice):[/bold] {_safe(text)}")
    FACE.send(you=text)
    return text


def _safe(text):
    from openjarvis.cli._voice_chat import _terminal_safe_text

    return _terminal_safe_text(text)


def install(lead, listener, listen=False, hands_free=False, claps=None):
    """Replace OpenJarvis's playback and prompt functions for this run."""
    import numpy as np
    import soundfile as sf

    from openjarvis.cli import _voice_chat, chat_cmd
    from openjarvis.speech import voice_io

    # next: how to start the next turn ("beep", "quiet" or None for the prompt)
    state = {"first": False, "next": "beep" if listen or hands_free else None,
             "said": (), "answering": False, "warm": False}
    original_speak = chat_cmd.speak

    def clapped():
        return claps is not None and claps.heard.is_set()

    def clicked():
        order = FACE.next_order()
        if order.get("do") in ("quit", "text"):
            FACE.orders.put(order)  # handled at the prompt
        return bool(order)

    def play_wav(audio, sample_rate=24000):
        try:
            data, rate = sf.read(io.BytesIO(audio), dtype="float32")
        except Exception:
            data = np.frombuffer(audio[: len(audio) // 2 * 2], "<i2") / 32768.0
            data, rate = data.astype("float32"), sample_rate
        if data.ndim > 1:
            data = data.mean(axis=1)
        if state["first"]:
            state["first"] = False
            state["started"] = time.monotonic()
            data = np.concatenate([np.zeros(int(lead * rate), "float32"), data])
        if listener:
            listener.playing(data, rate)
        position = 0  # where in the sound to (re)start
        while position < len(data):
            player, start, now = Player(data[position:], rate), time.monotonic(), position
            suspicious = False
            try:
                while player.playing():
                    if clicked():
                        raise Interrupted(None)
                    if listener and listener.heard.is_set():
                        suspicious = True
                        break
                    now = position + int((time.monotonic() - start - 0.1) * rate)
                    part = data[max(0, now): max(0, now) + rate // 20]
                    if len(part):
                        loud = float(np.sqrt(np.mean(part**2))) * 6
                        FACE.send(level=round(min(1.0, loud), 2))
                    time.sleep(0.04)
            finally:
                player.stop()
            if not suspicious:
                return
            said = listener.really_talking()
            if said:
                state["said"] = said
                raise Interrupted("quiet")
            # False alarm: carry on, repeating the last bit so no word is lost.
            position = max(position, now - int(0.35 * rate))
            listener.playing(data[position:], rate)

    def speak(text, console, session=None):
        global LAST_REPLY
        LAST_REPLY = speakable(text)
        state.update(first=True, answering=False, next="beep" if hands_free else None)
        FACE.forget_orders()
        FACE.send(state="speaking", reply=text)
        with listener or contextlib.nullcontext():
            try:
                original_speak(LAST_REPLY, console, session)
            except Interrupted as reason:
                state["next"] = reason.args[0]
                console.print("[dim](Stopped.)[/dim]")

    def wait_at_prompt(console, session):
        """Wait for typing, Enter, a click or a double clap."""
        if not FACE.out and not sys.stdin.isatty():
            line = sys.stdin.readline()
            return line.strip() if line else _voice_chat.VOICE_EXIT
        if not FACE.out:
            print("You> [type, or press Enter or clap twice to speak] ",
                  end="", flush=True)
        while True:
            if clapped():
                print()
                return listen_now(console, session, lead)
            if FACE.out:
                order = FACE.next_order()
                if order.get("do") == "quit":
                    return _voice_chat.VOICE_EXIT
                if order.get("do") == "text" and order.get("text", "").strip():
                    FACE.send(you=order["text"].strip())
                    return order["text"].strip()
                if order.get("do") == "talk":
                    return listen_now(console, session, 0.1)
                time.sleep(0.05)
            elif select.select([sys.stdin], [], [], 0.1)[0]:
                line = sys.stdin.readline()
                if not line:
                    return _voice_chat.VOICE_EXIT
                return line.strip() or listen_now(console, session, 0, False)

    def read_voice_input(console, session):
        if FACE.out and not state["warm"]:
            state["warm"] = True
            session.warm_up()
        if state["answering"]:  # the last question never got an answer
            state["answering"] = False
            if FACE.state == "thinking":
                FACE.send(error="No answer came back. Details are in "
                                "~/.openjarvis/lumina.log")
        if claps:
            claps.heard.clear()
        how, state["next"] = state["next"], None
        said, state["said"] = state["said"], ()
        try:
            if how:
                text = listen_now(console, session, lead, how == "beep", said)
            else:
                FACE.send(state="idle")
                try:
                    text = wait_at_prompt(console, session)
                except KeyboardInterrupt:
                    return None if FACE.out else _voice_chat.VOICE_EXIT
        except KeyboardInterrupt:
            console.print("[dim]Stopped listening.[/dim]")
            return None
        except Exception as exc:
            console.print(f"[yellow]Couldn't listen: {_safe(exc)}[/yellow]")
            FACE.send(error=f"I couldn't listen: {exc}")
            return None
        if isinstance(text, str) and wants_to_close(text):
            with contextlib.suppress(Exception):
                speak("Goodbye!", console, session)
            return "/quit"
        if isinstance(text, str) and not text.startswith("/"):
            state["answering"] = True
            FACE.send(state="thinking")
        return text

    class LuminaConsole(chat_cmd.Console):
        def print(self, *things, **options):
            super().print(*(thing.replace("OpenJarvis Chat", "Lumina")
                            if isinstance(thing, str) else thing for thing in things),
                          **options)

    chat_cmd.Console = LuminaConsole
    voice_io.play_wav = play_wav
    chat_cmd.speak = speak
    chat_cmd.read_voice_input = read_voice_input


def main():
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    parser.add_argument("--lead", type=float, default=0.6)
    parser.add_argument("--sensitivity", type=float, default=4.0)
    parser.add_argument("--listen", action="store_true")
    parser.add_argument("--computer", action="store_true")
    parser.add_argument("--hands-free", action="store_true")
    parser.add_argument("--headphones", action="store_true")
    parser.add_argument("--no-interrupt", action="store_true")
    parser.add_argument("--gui", action="store_true")  # used by lumina_orb.py
    options, jarvis_options = parser.parse_known_args()
    if options.sensitivity <= 0 or options.lead < 0:
        sys.exit("--sensitivity must be above 0 and --lead can't be negative.")

    if options.gui:
        FACE.connect()
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # tidy up on close
    if not shutil.which("parec"):
        sys.exit("Missing a sound tool. Run: sudo apt install pulseaudio-utils")
    listener = None
    if not options.no_interrupt:
        if options.headphones or start_echo_removal():
            listener = Listener(options.sensitivity)
            print("Talk while Lumina is speaking to interrupt her.")
        else:
            print("Echo removal isn't available, so interrupting by voice is off.\n"
                  "Use --headphones if you're wearing headphones.")

    install(options.lead, listener, options.listen, options.hands_free, Claps())

    if options.computer:
        allow_desktop_apps()
        jarvis_options += COMPUTER_OPTIONS
        print("Computer access is on. Lumina asks before each command.")

    from openjarvis.cli import main as jarvis

    sys.argv = ["jarvis", "chat", "--voice", *jarvis_options]
    jarvis()


if __name__ == "__main__":
    main()
