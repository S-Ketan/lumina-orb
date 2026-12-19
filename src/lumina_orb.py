#!/usr/bin/python3
"""Lumina: a small sun in the corner of your screen that you can talk to.

Run:      lumina [--computer] [--hands-free] [--sensitivity 5]
Needs:    lumina_voice.py in the same folder

If Lumina is already open, running this again makes her listen.
The window only draws and passes on clicks. lumina_voice.py does the rest.
"""

import argparse
import contextlib
import json
import math
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time

# Use X11 (through XWayland if needed): Wayland doesn't let a window choose its
# corner or stay on top.
os.environ.setdefault("GDK_BACKEND", "x11")

import gi  # noqa: E402

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
import cairo  # noqa: E402
from gi.repository import Gdk, GLib, Gtk, Pango  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
PYTHON = os.path.expanduser("~/.openjarvis/.venv/bin/python")
MODEL_ARGS = ["-m", "qwen3.5:4b", "--skip-runtime-panel"]
WIDTH, HEIGHT, ORB = 400, 640, 168
CARD_TEXT = WIDTH - 36  # inside the card padding

# Light colours, as red, green, blue from 0 to 1.
GOLD, WHITE_HOT = (1.00, 0.76, 0.34), (1.00, 0.96, 0.85)
EMBER, DAYLIGHT = (0.90, 0.42, 0.18), (0.50, 0.80, 1.00)
DIM = (0.62, 0.50, 0.40)

#            light, heart, brightness, eclipse (0 = full sun, 1 = covered)
LOOKS = {
    "starting": (EMBER, GOLD, 0.45, 0.0),
    "idle": (GOLD, (1.0, 0.90, 0.62), 0.72, 0.0),
    "listening": (DAYLIGHT, (0.93, 0.98, 1.0), 1.0, 0.0),
    "transcribing": (DAYLIGHT, WHITE_HOT, 0.9, 1.0),
    "thinking": (GOLD, WHITE_HOT, 0.95, 1.0),
    "speaking": (GOLD, WHITE_HOT, 1.0, 0.0),
    "asking": (EMBER, GOLD, 1.0, 1.0),
    "closed": (DIM, DIM, 0.4, 0.0),
}
CAPTIONS = {
    "starting": "Waking up",
    "idle": "Click or clap twice to talk",
    "listening": "Listening",
    "transcribing": "Working out what you said",
    "thinking": "Thinking",
    "speaking": "Click to stop",
    "asking": "Needs your OK",
    "closed": "Click to restart",
}
LIVELY = {"listening", "transcribing", "thinking", "speaking", "asking", "starting"}

CSS = b"""
window, .clear { background: transparent; }
.card { background: rgba(24, 29, 56, 0.95); border-radius: 18px; padding: 16px 18px; }
.card label { color: #f3efe6; font-size: 11.5pt; }
.card label.you { color: #a9b6dd; font-size: 10.5pt; }
.card label.problem { color: #ffb59a; }
.card label.command { color: #fff4d6; font-size: 10.5pt; padding: 10px; }
.card .well { background: #0f1328; border-radius: 8px; }
.caption { background: rgba(24, 29, 56, 0.88); color: #f3efe6; border-radius: 13px;
  padding: 5px 12px; font-size: 10pt; }
button { background: #2c3566; color: #f3efe6; border: none; border-radius: 9px;
  padding: 8px 16px; box-shadow: none; text-shadow: none; font-size: 11pt; }
button:hover { background: #3a4583; }
button:focus { box-shadow: 0 0 0 2px #8fd3ff; }
button:disabled { opacity: 0.45; }
button.allow { background: #ffc65c; }
.card button.allow label { color: #1b1405; font-weight: bold; }
button.allow:hover { background: #ffd685; }
button.small { padding: 3px 10px; font-size: 10pt; border-radius: 13px; }
entry { background: #0f1328; color: #fff4d6; border: 1px solid #55629f;
  border-radius: 9px; padding: 8px 10px; font-size: 11.5pt; caret-color: #ffc65c; }
entry:focus { border-color: #8fd3ff; box-shadow: none; }
"""


def socket_path():
    folder = os.environ.get("XDG_RUNTIME_DIR") or os.path.expanduser("~")
    return os.path.join(folder, "lumina.sock")


def wake_open_copy():
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        try:
            sock.sendto(b"clap", socket_path())
            return True
        except OSError:
            return False


def markup(text):
    """Show simple Markdown as bold and code instead of raw symbols."""
    text = re.sub(r"```\w*\n?(.*?)(```|$)", r"`\1`", text.strip(), flags=re.S)
    text = GLib.markup_escape_text(text)
    text = re.sub(r"`([^`]+)`", lambda m: f"<tt>{m[1].strip()}</tt>", text)
    text = re.sub(r"\*\*([^*\n]+)\*\*", r"<b>\1</b>", text)
    text = re.sub(r"^#{1,6}\s+(.*)$", r"<b>\1</b>", text, flags=re.M)
    text = re.sub(r"^(\s*)[-*]\s+", "\\1\u2022 ", text, flags=re.M)
    return re.sub(r"(?<![*\w])\*([^*\n]+)\*(?![*\w])", r"<i>\1</i>", text)


class Sun(Gtk.DrawingArea):
    """Draws Lumina. All the movement comes from her state and the sound level."""

    def __init__(self):
        super().__init__()
        self.set_size_request(ORB, ORB)
        self.state, self.level, self.target = "starting", 0.0, 0.0
        self.now = list(self._look())
        self.clock = self.last = time.monotonic()
        settings = Gtk.Settings.get_default()
        self.still = not settings.get_property("gtk-enable-animations")
        self.connect("draw", self.draw)
        self._tick()

    def _look(self):
        light, heart, bright, eclipse = LOOKS[self.state]
        return [*light, *heart, bright, eclipse]

    def _tick(self):
        now = time.monotonic()
        step, self.last = min(now - self.last, 0.2), now
        self.clock += 0 if self.still else step
        ease = 1.0 if self.still else 1 - math.exp(-step * 6)
        self.now = [a + (b - a) * ease for a, b in zip(self.now, self._look(), strict=True)]
        self.level += (self.target - self.level) * (1 - math.exp(-step * 16))
        self.target *= math.exp(-step * 5)
        self.queue_draw()
        # Barely any work while she's waiting.
        GLib.timeout_add(33 if self.state in LIVELY else 100, self._tick)
        return False

    def draw(self, _widget, cr):
        r, g, b, hr, hg, hb, bright, eclipse = self.now
        t, level = self.clock, self.level
        cr.translate(ORB / 2, ORB / 2)
        breath = 0.5 + 0.5 * math.sin(t * 0.9)
        size = 31 + 1.5 * breath + 5 * level
        cr.set_operator(cairo.OPERATOR_OVER)

        # Glow: fades to nothing before the edge, so no square shows.
        reach = ORB / 2 - 1
        glow = cairo.RadialGradient(0, 0, size * 0.7, 0, 0, reach)
        strength = bright * (0.42 + 0.06 * breath + 0.3 * level)
        for stop, part in ((0, 1), (0.25, 0.45), (0.55, 0.13), (1, 0)):
            glow.add_color_stop_rgba(stop, r, g, b, strength * part)
        cr.set_source(glow)
        cr.arc(0, 0, reach, 0, 2 * math.pi)
        cr.fill()

        # Corona: layered soft flames whose length follows the voice.
        for layer in range(5):
            count, turn = 5 + 2 * layer, (0.10 + 0.03 * layer) * (-1) ** layer
            cr.new_path()
            for i in range(181):
                a = i / 180 * 2 * math.pi
                wave = (0.6 * math.sin(a * count + t * (0.9 + 0.2 * layer))
                        + 0.4 * math.sin(a * (count + 3) - t * 1.3 + layer)
                        + 0.3 * math.sin(a * 2 + t * 0.6 + layer * 2))
                flare = size + 2 + (0.5 + 0.5 * wave) * (
                    5 + 24 * level + 6 * eclipse) * (0.45 + 0.17 * layer)
                flare = min(flare, reach - 4)
                cr.line_to(flare * math.cos(a + t * turn), flare * math.sin(a + t * turn))
            cr.close_path()
            fire = cairo.RadialGradient(0, 0, size * 0.85, 0, 0, size + 14 + 26 * level)
            fire.add_color_stop_rgba(0, r, g, b, 0.34 * bright)
            fire.add_color_stop_rgba(1, r, g, b, 0)
            cr.set_source(fire)
            cr.fill()

        # The sun itself, hottest a little above the middle.
        disc = cairo.RadialGradient(-size * 0.2, -size * 0.28, 0, 0, 0, size)
        power = 0.7 + 0.3 * bright
        disc.add_color_stop_rgba(0, hr * power, hg * power, hb * power, 1)
        disc.add_color_stop_rgba(0.55, (r + hr) / 2 * power, (g + hg) / 2 * power,
                                 (b + hb) / 2 * power, 1)
        disc.add_color_stop_rgba(0.93, r * power, g * power, b * power, 1)
        disc.add_color_stop_rgba(1, r * power, g * power, b * power, 0)
        cr.set_source(disc)
        cr.arc(0, 0, size, 0, 2 * math.pi)
        cr.fill()

        if eclipse < 0.02:
            return
        # Thinking: a moon slides across and leaves a burning ring.
        slide = (1 - eclipse) * size * 2.1
        cr.save()
        cr.arc(0, 0, size + 0.5, 0, 2 * math.pi)
        cr.clip()
        cr.set_source_rgba(0.055, 0.065, 0.14, 1)
        cr.arc(slide, -slide * 0.35, size - 2.5, 0, 2 * math.pi)
        cr.fill()
        cr.restore()
        # The bright bead on the rim travels while she works, and waits when asking.
        angle = -0.9 if self.state == "asking" else t * 1.5
        bx, by = (size - 1) * math.cos(angle), (size - 1) * math.sin(angle)
        bead = cairo.RadialGradient(bx, by, 0, bx, by, 15)
        bead.add_color_stop_rgba(0, 1, 1, 0.96, eclipse)
        bead.add_color_stop_rgba(0.25, hr, hg, hb, 0.75 * eclipse)
        bead.add_color_stop_rgba(1, r, g, b, 0)
        cr.set_source(bead)
        cr.arc(bx, by, 15, 0, 2 * math.pi)
        cr.fill()


class Lumina(Gtk.Window):
    def __init__(self, options):
        super().__init__(title="Lumina")
        self.options, self.state, self.process = options, "starting", None
        self.hide_timer, self.drag, self.hover, self.closing = 0, None, False, False
        self.leave_timer = 0

        self.set_decorated(False)
        self.set_keep_above(True)
        self.stick()
        self.set_skip_taskbar_hint(True)
        self.set_skip_pager_hint(True)
        self.set_focus_on_map(False)  # never take the keyboard from your work
        self.set_resizable(False)
        self.set_default_size(WIDTH, HEIGHT)
        self.set_app_paintable(True)
        visual = self.get_screen().get_rgba_visual()
        if visual:
            self.set_visual(visual)
        style = Gtk.CssProvider()
        style.load_from_data(CSS)
        Gtk.StyleContext.add_provider_for_screen(
            self.get_screen(), style, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1)
        self.connect("draw", self._clear)

        # Card: what was said, approvals, and the typing box.
        self.you = self._label("you")
        self.reply = self._label("reply")
        self.reply.set_selectable(True)
        self.reply.set_can_focus(False)
        self.reply_scroll = self._scroller(self.reply, "clear")

        self.ask_title = self._label("title")
        self.ask_title.set_text("Run this on your laptop?")
        self.command = self._label("command")
        self.command.set_line_wrap_mode(Pango.WrapMode.CHAR)
        self.command_scroll = self._scroller(self.command, "well")
        self.refuse, self.allow = Gtk.Button(label="Refuse"), Gtk.Button(label="Allow")
        self.allow.get_style_context().add_class("allow")
        self.refuse.connect("clicked", lambda *_: self.answer("refuse"))
        self.allow.connect("clicked", lambda *_: self.answer("allow"))
        choices = Gtk.Box(spacing=8, homogeneous=True)
        choices.pack_start(self.refuse, True, True, 0)
        choices.pack_start(self.allow, True, True, 0)
        self.ask_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        for part in (self.ask_title, self.command_scroll, choices):
            self.ask_box.pack_start(part, False, False, 0)

        self.entry = Gtk.Entry(placeholder_text="Ask Lumina")
        self.entry.connect("activate", self.send_text)
        self.card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.card.get_style_context().add_class("card")
        for part in (self.you, self.reply_scroll, self.ask_box, self.entry):
            self.card.pack_start(part, False, False, 0)

        # Bottom row: caption and small buttons, then the sun.
        self.caption = Gtk.Label(label=CAPTIONS["starting"])
        self.caption.get_style_context().add_class("caption")
        self.type_button = self._small("Type", self.toggle_entry)
        self.close_button = self._small("Close", lambda *_: self.quit())
        self.tools = Gtk.Box(spacing=6, halign=Gtk.Align.END)
        self.tools.pack_start(self.type_button, False, False, 0)
        self.tools.pack_start(self.close_button, False, False, 0)
        side = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6,
                       valign=Gtk.Align.CENTER, halign=Gtk.Align.END)
        side.pack_start(self.caption, False, False, 0)
        side.pack_start(self.tools, False, False, 0)
        self.caption.set_halign(Gtk.Align.END)
        self.sun = Sun()
        self.sun_box = Gtk.EventBox(visible_window=False, above_child=True)
        self.sun_box.add(self.sun)
        self.sun_box.add_events(Gdk.EventMask.BUTTON_PRESS_MASK
                                | Gdk.EventMask.BUTTON_RELEASE_MASK
                                | Gdk.EventMask.POINTER_MOTION_MASK)
        self.sun_box.connect("button-press-event", self._press)
        self.sun_box.connect("motion-notify-event", self._move)
        self.sun_box.connect("button-release-event", self._release)
        self.sun_box.set_tooltip_text("Click to talk. Drag to move. Right-click for more.")
        self.sun_box.set_halign(Gtk.Align.END)
        side.set_margin_end(ORB // 2 + 44)  # right beside the sun, over her glow
        self.row = Gtk.Overlay()
        self.row.add(self.sun_box)
        self.row.add_overlay(side)
        self.side = side
        self.menu = Gtk.Menu()
        for text, action in (("Type to Lumina", self.toggle_entry),
                             ("Close Lumina", lambda *_: self.quit())):
            item = Gtk.MenuItem(label=text)
            item.connect("activate", action)
            self.menu.append(item)
        self.menu.show_all()
        self.menu.attach_to_widget(self, None)
        column = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, valign=Gtk.Align.END)
        column.pack_start(self.card, False, False, 0)
        column.pack_start(self.row, False, False, 0)
        self.add(column)

        self.add_events(Gdk.EventMask.ENTER_NOTIFY_MASK | Gdk.EventMask.LEAVE_NOTIFY_MASK)
        self.connect("enter-notify-event", self._enter)
        self.connect("leave-notify-event", self._leave)
        self.connect("key-press-event", self._key)
        self.connect("delete-event", lambda *_: self.quit() or True)
        column.connect("size-allocate", lambda *_: GLib.idle_add(self._shape))
        self.show_all()
        for part in (self.card, self.you, self.reply_scroll, self.ask_box, self.entry,
                     self.tools):
            part.hide()
        self._place()
        self.start()

    # ---- building blocks ----

    def _label(self, name):
        label = Gtk.Label(wrap=True, xalign=0, max_width_chars=42)
        label.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        label.get_style_context().add_class(name)
        return label

    def _scroller(self, label, name):
        scroller = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER,
                                      overlay_scrolling=False)
        scroller.add(label)
        for part in (scroller, scroller.get_child()):
            part.get_style_context().add_class(name)
        return scroller

    def _fit(self, scroller, label):
        """Make room for all the text, with a scrollbar once it gets long."""
        label.show()
        needed = label.get_preferred_height_for_width(CARD_TEXT - 14).natural_height
        scroller.set_size_request(CARD_TEXT, min(needed + 2, 240))
        scroller.get_vadjustment().set_value(0)

    def _small(self, text, action):
        button = Gtk.Button(label=text)
        button.get_style_context().add_class("small")
        button.connect("clicked", action)
        return button

    def _clear(self, _widget, cr):
        cr.set_operator(cairo.OPERATOR_SOURCE)
        if self.get_screen().is_composited():
            cr.set_source_rgba(0, 0, 0, 0)
        else:
            cr.set_source_rgb(0.06, 0.07, 0.14)
        cr.paint()
        cr.set_operator(cairo.OPERATOR_OVER)
        return False

    def _place(self):
        display = self.get_display()
        monitor = display.get_primary_monitor() or display.get_monitor(0)
        area = monitor.get_workarea()
        self.move(area.x + area.width - WIDTH - 12, area.y + area.height - HEIGHT - 6)

    def _shape(self):
        """Let clicks through everywhere except on Lumina herself."""
        window = self.get_window()
        if not window:
            return
        region = cairo.Region()

        def add(part, inset=0):
            if not (part.get_visible() and part.get_mapped()):
                return None
            x, y = part.translate_coordinates(self, 0, 0)
            width, height = part.get_allocated_width(), part.get_allocated_height()
            box = cairo.RectangleInt(x + inset, y + inset, max(1, width - 2 * inset),
                                     max(1, height - 2 * inset))
            region.union(box)
            return box

        add(self.card)
        sun = add(self.sun_box, 34)
        add(self.caption)
        tools = add(self.tools)
        if sun and tools:
            # One solid area from the buttons to the sun, with a little slack, so
            # they don't vanish while the mouse is on its way to them.
            left, _ = self.side.translate_coordinates(self, 0, 0)
            left = max(0, left - 16)
            region.union(cairo.RectangleInt(left, sun.y, sun.x + sun.width - left,
                                            sun.height))
        window.input_shape_combine_region(region, 0, 0)

    # ---- talking to lumina_voice.py ----

    def start(self):
        self.set_state("starting")
        command = [PYTHON, os.path.join(HERE, "lumina_voice.py"), "--gui", *MODEL_ARGS]
        command += ["--computer"] if self.options.computer else []
        command += ["--hands-free"] if self.options.hands_free else []
        command += ["--listen"] if self.options.listen else []
        command += self.options.voice  # such as --sensitivity 5
        self.got_ready = False
        try:
            self.process = subprocess.Popen(command, stdin=subprocess.PIPE,
                                            stdout=subprocess.PIPE, text=True, bufsize=1)
        except OSError as problem:
            self.process = None
            self.problem(f"I couldn't start: {problem}")
            self.set_state("closed")
            return
        threading.Thread(target=self._listen, args=(self.process,), daemon=True).start()

    def _listen(self, process):
        for line in process.stdout:
            try:
                GLib.idle_add(self.handle, json.loads(line))
            except ValueError:
                continue
        GLib.idle_add(self.ended, process, process.wait())

    def order(self, do, **more):
        if self.process and self.process.poll() is None:
            try:
                self.process.stdin.write(json.dumps({"do": do, **more}) + "\n")
                self.process.stdin.flush()
            except OSError:
                pass

    def handle(self, event):
        if "level" in event:
            self.sun.target = max(self.sun.target, event["level"])
            return
        if "you" in event:
            self.you.set_text(event["you"])
            self.you.show()
            self.reply_scroll.hide()
            self.show_card()
        if "reply" in event:
            self.reply.get_style_context().remove_class("problem")
            self.reply.set_markup(markup(event["reply"]))
            self._fit(self.reply_scroll, self.reply)
            self.reply_scroll.show()
            self.show_card()
        if "ask" in event:
            # No hyphens where a long command wraps: it must read exactly as it runs.
            saving = event["ask"].startswith("Save a ")
            self.ask_title.set_text("Save this file?" if saving
                                    else "Run this on your laptop?")
            self.command.set_markup('<span font_family="monospace" insert_hyphens="false">'
                                    + GLib.markup_escape_text(event["ask"]) + "</span>")
            self._fit(self.command_scroll, self.command)
            self.ask_box.show()
            self.allow.set_sensitive(False)  # a moment, so a stray click can't allow
            GLib.timeout_add(900, lambda: self.allow.set_sensitive(True))
            self.refuse.grab_focus()
            self.show_card()
        if "state" in event:
            self.set_state(event["state"])
        if "error" in event:
            self.problem(event["error"])

    def ended(self, process, code):
        if process is not self.process:
            return
        if self.closing or self.got_ready and code == 0:
            Gtk.main_quit()
            return
        self.problem("I stopped unexpectedly. Details are in ~/.openjarvis/lumina.log"
                     if self.got_ready else
                     "I couldn't start. Is Ollama running? Details are in "
                     "~/.openjarvis/lumina.log")
        self.set_state("closed")

    # ---- showing things ----

    def set_state(self, state):
        if state not in LOOKS:
            return
        self.state = self.sun.state = state
        self.got_ready = getattr(self, "got_ready", False) or state in (
            "idle", "listening")
        if state != "asking":
            self.ask_box.hide()
        self.caption.set_text(CAPTIONS[state])
        self._update_side()
        if state == "idle":
            self.fade_later()

    def _update_side(self):
        resting = self.state == "idle" and not self.hover
        self.caption.set_visible(not resting)
        self.tools.set_visible(self.hover)
        GLib.idle_add(self._shape)

    def problem(self, text):
        self.reply.get_style_context().add_class("problem")
        self.reply.set_text(text)
        self._fit(self.reply_scroll, self.reply)
        self.reply_scroll.show()
        self.show_card()

    def show_card(self):
        self._cancel_fade()
        self.card.set_opacity(1)
        self.card.show()

    def _cancel_fade(self):
        if self.hide_timer:
            GLib.source_remove(self.hide_timer)
            self.hide_timer = 0

    def fade_later(self, seconds=9):
        self._cancel_fade()
        self.hide_timer = GLib.timeout_add_seconds(seconds, self._fade)

    def _fade(self):
        self.hide_timer = 0
        if self.state != "idle" or self.hover or self.entry.get_visible():
            return False
        self.card.hide()
        self.you.hide()
        self.reply_scroll.hide()
        return False

    # ---- what you do ----

    def answer(self, choice):
        self.ask_box.hide()
        self.order(choice)

    def toggle_entry(self, *_):
        if self.entry.get_visible():
            self.entry.hide()
            if not (self.you.get_visible() or self.reply_scroll.get_visible()):
                self.card.hide()
            self.fade_later()
        else:
            self.entry.show()
            self.show_card()
            self.present_with_time(Gtk.get_current_event_time())
            self.entry.grab_focus()

    def send_text(self, *_):
        text = self.entry.get_text().strip()
        if text and self.state == "idle":
            self.entry.set_text("")
            self.order("text", text=text)

    def click(self):
        if self.state == "closed":
            self.card.hide()
            self.reply_scroll.hide()
            self.start()
        elif self.state == "idle":
            self.order("talk")
        elif self.state != "asking":
            self.order("stop")

    def quit(self):
        if self.closing or not (self.process and self.process.poll() is None):
            Gtk.main_quit()
            return
        self.closing = True
        self.hide()
        self.order("quit")
        GLib.timeout_add_seconds(4, self._force_quit)

    def _force_quit(self):
        if self.process and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.kill()
        Gtk.main_quit()

    def _press(self, _widget, event):
        if event.button == 3:
            self.menu.popup_at_pointer(event)
            return
        if event.button == 1 and event.type == Gdk.EventType.BUTTON_PRESS:
            self.drag = (event.x_root, event.y_root, *self.get_position(), False)

    def _move(self, _widget, event):
        if not self.drag:
            return
        x, y, left, top, moved = self.drag
        dx, dy = event.x_root - x, event.y_root - y
        if moved or math.hypot(dx, dy) > 6:
            self.drag = (x, y, left, top, True)
            self.move(int(left + dx), int(top + dy))

    def _release(self, _widget, event):
        if event.button == 1 and self.drag:
            moved, self.drag = self.drag[4], None
            if not moved:
                self.click()

    def _enter(self, *_):
        if self.leave_timer:
            GLib.source_remove(self.leave_timer)
            self.leave_timer = 0
        self.hover = True
        self._update_side()

    def _leave(self, _widget, event):
        if event.detail != Gdk.NotifyType.INFERIOR and not self.leave_timer:
            self.leave_timer = GLib.timeout_add(1500, self._left)  # time to come back

    def _left(self):
        self.leave_timer = 0
        self.hover = False
        self._update_side()
        if self.state == "idle":
            self.fade_later(5)
        return False

    def _key(self, _widget, event):
        if event.keyval == Gdk.KEY_Escape:
            if self.entry.get_visible():
                self.toggle_entry()
            elif self.state == "asking":
                self.answer("refuse")
            elif self.state not in ("idle", "closed"):
                self.order("stop")
            return True
        return False


def main():
    parser = argparse.ArgumentParser(description="Lumina, in the corner of your screen.")
    parser.add_argument("--computer", action="store_true")
    parser.add_argument("--hands-free", action="store_true")
    parser.add_argument("--listen", action="store_true", help="listen as soon as she opens")
    options, voice_options = parser.parse_known_args()
    saved = os.path.join(HERE, "voice-options")  # written by install.sh
    with contextlib.suppress(OSError):
        with open(saved) as file:
            voice_options = file.read().split() + voice_options
    options.voice = voice_options
    if wake_open_copy():
        print("Lumina is already open: told her to listen.")
        return
    for needed in (PYTHON, os.path.join(HERE, "lumina_voice.py")):
        if not os.path.exists(needed):
            sys.exit(f"Missing: {needed}")
    GLib.set_prgname("lumina")
    Gdk.set_program_class("lumina")
    lumina = Lumina(options)
    for sign in (signal.SIGINT, signal.SIGTERM):
        GLib.unix_signal_add(GLib.PRIORITY_HIGH, sign, lumina.quit)
    Gtk.main()


if __name__ == "__main__":
    main()
