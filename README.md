# Lumina orb

A small sun in the corner of your Linux desktop that you can talk to. It's a
voice and desktop add-on for [OpenJarvis](https://github.com/open-jarvis/OpenJarvis),
which runs the AI model on your own computer.

![Lumina listening, thinking, asking before running a command, and speaking](docs/lumina.png)

This is a personal project, so far run on one laptop. It was built with a lot of
help from an AI assistant. It isn't affiliated with the OpenJarvis team.

## What it does

- **Clap twice** to open Lumina or to start talking. Clicking the sun works too.
- **Talk over her** to interrupt. She recognises her own voice in the microphone,
  and pauses to check that a sound is really speech before she stops.
- **See what she's doing:** blue while listening, an eclipse while thinking,
  flares while speaking.
- **Approve commands** with Allow and Refuse buttons that show the exact command.
- **Leave the GPU to the chat model:** speech runs on the processor, which helps
  with 4 GB graphics cards.

## Requirements

- Ubuntu with GNOME. It's written for 22.04, and other systems are untested.
- OpenJarvis with its voice packages, and the `qwen3.5:4b` model in Ollama.

Developed against OpenJarvis commit `17e9a26` (16 December 2026). Lumina replaces
some of OpenJarvis's internal functions while it runs, so **a newer OpenJarvis may
break it**. It doesn't change OpenJarvis's files.

## Install

1. [Install OpenJarvis](https://open-jarvis.github.io/OpenJarvis/getting-started/install/).
2. Add its voice packages (several GB):

   ```bash
   sudo apt install libportaudio2 espeak-ng
   cd ~/.openjarvis/src
   uv pip install --python ~/.openjarvis/.venv/bin/python -e '.[speech,voice]'
   jarvis config set speech.device cpu
   ollama pull qwen3.5:4b
   ```

3. In this folder, run:

   ```bash
   ./install.sh
   ```

The installer sets OpenJarvis's `agent.default_system_prompt` so that the assistant
calls itself Lumina. This replaces a prompt you set yourself, unless it already
mentions Lumina.

## Use

| Command | What it does |
|---|---|
| `lumina` | Open her, or make her listen if she's open |
| `lumina claps on` / `off` | Turn the double clap on or off |
| `lumina claps test` | Check whether your claps are heard |
| `lumina terminal` | Use her in a terminal |
| `lumina log` | See what she heard and did last |
| `lumina help` | List everything |

Say "stop" to make her wait. To close her, ask in your own words, spoken or typed, such as
"goodbye", "you can close now" or "that's all". Requests about something else, like
"close the file", don't close her. Right-click the sun for a menu.

If talking over her doesn't stop her, run `./install.sh --sensitivity 5`. If coughs or
noises stop her, use 3. The default is 4. For one session only: `lumina --sensitivity 5`.

## Computer access

This is **off by default**. `./install.sh --computer` lets her read files and run
shell commands as your user.

- She can save **new** text, Markdown and PDF files, after you approve each one. She
  never replaces or adds to an existing file.
- She asks before every command. An approved command can delete or change anything
  you can, and small models make mistakes, so read it first.
- **Reading files doesn't ask.** OpenJarvis blocks some sensitive files, but that
  isn't complete protection.

## Privacy

The microphone is on while the clap detector runs, which is whenever you're logged
in, unless you turn it off with `lumina claps off`. Clap detection happens in memory
and nothing is recorded. Speech recognition, the voice and the model run locally
with the setup above. What she hears is written to `~/.openjarvis/lumina.log`, which
is replaced each time she opens. OpenJarvis asks about its own usage sharing when you
install it.

## Known limits

- Sharp noises near the microphone can occasionally pass for a double clap.
- Other people talking, or a TV, can interrupt her.
- She can't see your screen or click in other apps.

## Code

| File | Purpose |
|---|---|
| `src/lumina_orb.py` | The window (GTK 3, drawn with Cairo) |
| `src/lumina_voice.py` | Listening, speaking, interrupting and approvals |
| `src/lumina_clap.py` | The clap detector and its background service |
| `src/lumina_pdf.py` | Turns text she writes into a PDF |
| `src/lumina` | The `lumina` command |

After a change, run `./install.sh` again. To use another model, change `qwen3.5:4b`
in `lumina_orb.py`, `lumina_clap.py` and `lumina`.

Tests: `~/.openjarvis/.venv/bin/python -m pytest tests` (needs `pytest`).

## Remove

```bash
./install.sh --remove
```

## Licence

[Apache 2.0](LICENSE), the same as OpenJarvis.
