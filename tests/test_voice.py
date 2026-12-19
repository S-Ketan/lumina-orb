"""Text handling that doesn't need a microphone or a model."""

import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent / "src"))
import lumina_voice as voice  # noqa: E402


@pytest.mark.parametrize("written, spoken", [
    ("I'm **Lumina**, hello.", "I'm Lumina, hello."),
    ("- Open `Files`\n- Click it", "Open Files. Click it"),
    ("3 * 4 is 12", "3 times 4 is 12"),
    ("Your folder is ros2_ws", "Your folder is ros2_ws"),
])
def test_formatting_is_not_read_out(written, spoken):
    assert voice.speakable(written) == spoken


def test_command_is_shown_exactly():
    prompt = "Allow execution of tool 'shell_exec' with args {'command': \"rm 'a b' && ls\"}?"
    assert voice.readable_request(prompt) == "rm 'a b' && ls"


def test_anything_unusual_is_shown_in_full():
    prompt = "Allow execution of tool 'other' with args {'x': 1}?"
    assert voice.readable_request(prompt) == prompt


def test_own_words_are_recognised(monkeypatch):
    monkeypatch.setattr(voice, "LAST_REPLY", "The history of robotics is long and interesting.")
    assert voice.echo_of_reply("history of robotics is long")
    assert not voice.echo_of_reply("what about my files")


def test_stop_and_goodbye():
    assert voice.plain("Lumina, stop!") in voice.PAUSE_WORDS
    assert voice.plain("Goodbye, Lumina.") in voice.QUIT_WORDS


@pytest.mark.parametrize("command, expected", [
    ("gedit '/home/me/Desktop/my notes.txt'", True),
    ("/usr/bin/gedit notes.txt", True),
    ("gedit notes.txt; rm notes.txt", False),
    ("ls gedit", False),
    ("gedit $(cat list)", False),
    ("gedit 'unfinished", False),
])
def test_only_plain_app_launches_are_left_running(command, expected):
    assert voice.opens_window(command, {"gedit"}) is expected


def test_saving_a_file_is_described_plainly(tmp_path, monkeypatch):
    monkeypatch.setattr(voice, "desktop_folder", lambda: str(tmp_path))
    details = {"path": "essay.txt", "content": "Robots are useful. " * 50}
    prompt = f"Allow execution of tool 'file_write' with args {details}?"
    shown = voice.readable_request(prompt)
    assert shown.startswith(f"Save a new file as\n{tmp_path}/essay.txt")
    assert "150 words" in shown
    (tmp_path / "essay.txt").write_text("mine")
    assert "already exists" in voice.readable_request(prompt)


@pytest.mark.parametrize("said", [
    "Goodbye, Lumina.", "Lumina, close yourself.", "You can close now, thanks.",
    "Could you please shut down?", "OK, that's all for now.", "Turn yourself off.",
    "Bye bye!", "Exit", "Close.", "Alright, I'm done. Thank you!", "Good night Lumina",
])
def test_asking_her_to_close(said):
    assert voice.wants_to_close(said)


@pytest.mark.parametrize("said", [
    "Close the file on my desktop.", "Shut down my computer.", "Turn off the lights.",
    "How do I exit vim?", "What does goodbye mean in German?", "Close Firefox.",
    "Stop.", "Never mind.", "Don't close yet.", "Say goodbye to my friend.",
])
def test_other_requests_do_not_close_her(said):
    assert not voice.wants_to_close(said)
