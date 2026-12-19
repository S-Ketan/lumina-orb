#!/usr/bin/python3
"""Turn text from Lumina into a simple A4 PDF. Never replaces an existing file.

Usage: /usr/bin/python3 lumina_pdf.py OUTPUT.pdf < text

Understands a little Markdown: # headings, - lists, **bold**, *italic*, `code`.
Uses Ubuntu's own Cairo and Pango, the same libraries that draw the orb.
"""

import os
import re
import sys
import tempfile

import gi

gi.require_version("Pango", "1.0")
gi.require_version("PangoCairo", "1.0")
import cairo  # noqa: E402
from gi.repository import GLib, Pango, PangoCairo  # noqa: E402

WIDTH, HEIGHT = 595.28, 841.89  # A4, in points
MARGIN = 72  # one inch
SIZES = {1: "x-large", 2: "large", 3: "medium"}


def inline(text):
    """Bold, italic and code inside a line, falling back to plain text."""
    plain = GLib.markup_escape_text(text)
    styled = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", plain)
    styled = re.sub(r"(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])", r"<i>\1</i>", styled)
    styled = re.sub(r"`([^`]+)`", r"<tt>\1</tt>", styled)
    try:
        Pango.parse_markup(styled, -1, "\0")
        return styled
    except GLib.Error:
        return plain


def markup(source):
    """Turn the text into Pango markup, one block per paragraph, heading or item."""
    blocks, lines = [], []

    def end_paragraph():
        if lines:
            blocks.append(("text", inline(" ".join(lines))))
            lines.clear()

    for line in source.replace("\r", "").split("\n"):
        stripped = line.strip()
        heading = re.match(r"(#{1,3})\s+(.*)", stripped)
        item = re.match(r"([-*\u2022]|\d+[.)])\s+(.*)", stripped)
        if not stripped:
            end_paragraph()
        elif heading:
            end_paragraph()
            blocks.append(("heading", '<span size="%s" weight="bold">%s</span>'
                           % (SIZES[len(heading[1])], inline(heading[2]))))
        elif item:
            end_paragraph()
            mark = "\u2022" if item[1] in "-*\u2022" else item[1]
            blocks.append(("item", f"{GLib.markup_escape_text(mark)}  {inline(item[2])}"))
        else:
            lines.append(stripped)
    end_paragraph()

    out = ""
    for index, (kind, text) in enumerate(blocks):
        if index:
            out += "\n" if kind == "item" and blocks[index - 1][0] == "item" else "\n\n"
        out += text
    return out


def draw(text, filename):
    surface = cairo.PDFSurface(filename, WIDTH, HEIGHT)
    title = re.search(r"^#\s+(.+)$", text, re.M)
    if title and hasattr(cairo, "PDFMetadata"):
        surface.set_metadata(cairo.PDFMetadata.TITLE, title[1].strip())
    cr = cairo.Context(surface)
    layout = PangoCairo.create_layout(cr)
    layout.set_width(int((WIDTH - 2 * MARGIN) * Pango.SCALE))
    layout.set_wrap(Pango.WrapMode.WORD_CHAR)
    layout.set_font_description(Pango.FontDescription("Serif 11.5"))
    layout.set_spacing(int(2.5 * Pango.SCALE))
    layout.set_markup(markup(text), -1)

    # Place the lines one by one, so that long text flows onto more pages.
    room, top, line = (HEIGHT - 2 * MARGIN) * Pango.SCALE, 0, layout.get_iter()
    while True:
        _, box = line.get_line_extents()
        if box.y + box.height - top > room:
            cr.show_page()
            top = box.y
        cr.move_to(MARGIN + box.x / Pango.SCALE,
                   MARGIN + (line.get_baseline() - top) / Pango.SCALE)
        PangoCairo.show_layout_line(cr, line.get_line_readonly())
        if not line.next_line():
            break
    surface.finish()


def save(text, path):
    folder = os.path.dirname(os.path.abspath(path))
    handle, draft = tempfile.mkstemp(suffix=".pdf", dir=folder)
    os.close(handle)
    try:
        draw(text, draft)
        try:
            os.link(draft, path)  # fails if the file exists: nothing is replaced
        except FileExistsError:
            raise
        except OSError:  # a drive without links, such as a USB stick
            with open(draft, "rb") as source, open(path, "xb") as target:
                target.write(source.read())
    finally:
        os.unlink(draft)


def main():
    if len(sys.argv) != 2 or not sys.argv[1].lower().endswith(".pdf"):
        sys.exit("Usage: lumina_pdf.py OUTPUT.pdf < text")
    try:
        save(sys.stdin.read(), sys.argv[1])
    except FileExistsError:
        sys.exit(f"{sys.argv[1]} already exists.")
    except OSError as problem:
        sys.exit(str(problem))


if __name__ == "__main__":
    main()
