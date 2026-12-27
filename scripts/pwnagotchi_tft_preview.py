#!/usr/bin/env python3
"""Mock Pwnagotchi TFT preview: 480x320 landscape PNG, Pillow only.

Renders what the Pwnagotchi UI *would* draw on the ili9486 480x320 TFT
(piscreen, rotate=0) using the waveshare35lcd landscape layout, without
importing pwnagotchi, starting bettercap/pwnagotchi, or touching the
display, the radio, or monitor mode. Safe to run any time.

Layout constants are copied from the installed package (read 2026-12-26):
  /opt/pwnagotchi/pwnagotchi/ui/hw/waveshare3in5lcd.py  Waveshare35lcd.layout()
      fonts.setup(12, 10, 12, 70, 25, 9)
      width=480 height=320 face=(110,100) name=(10,30) channel=(0,0)
      aps=(80,0) uptime=(400,0) line1=[0,14,480,14] line2=[0,300,480,300]
      friend_face=(0,220) friend_name=(50,225) shakes=(10,300)
      mode=(440,300) status pos=(80,200) max=100
  /opt/pwnagotchi/pwnagotchi/ui/fonts.py
      setup(bold, bold_small, medium, huge, bold_big, small), DejaVuSansMono
  /opt/pwnagotchi/pwnagotchi/ui/view.py
      labels CH / APS / UP / PWND , mode AUTO, name rendered as "<name>>"
  /opt/pwnagotchi/pwnagotchi/ui/components.py
      LabeledValue value x = pos_x + 5 + 5*len(label)  (replicated exactly,
      including its tight label/value spacing at 12px)
      Text wrap uses textwrap.TextWrapper(width=max_length)

Two upstream quirks this preview makes visible (not fixed here):
  1. view.py takes the face position from config ui.faces.position_x/y
     (defaults.toml: 0, 34), NOT from layout()['face']=(110, 100).
     For this TFT the config should set position_x=110, position_y=100,
     otherwise the 70px face renders at the top-left over name/status.
     This script draws the face at the layout position (110, 100).
  2. status max=100 means wrap width is 100 *characters*. At Medium 12px
     DejaVuSansMono (~7.2px/char) starting at x=80, any status line longer
     than ~55 chars runs off the right edge instead of wrapping.
     --check fails if the chosen status (or any element) leaves the canvas.

Usage:
  python3 scripts/pwnagotchi_tft_preview.py                 # /tmp/pwnagotchi-tft-preview.png
  python3 scripts/pwnagotchi_tft_preview.py --check         # render + assert size/mode/fit
  python3 scripts/pwnagotchi_tft_preview.py --invert        # white on black
  python3 scripts/pwnagotchi_tft_preview.py --name ragnar --face '(^_^)' \
      --status '...' --channel 06 --aps '12 (34)' --shakes '3 (17)' \
      --uptime 01:23:45 --mode AUTO --out /tmp/preview.png
"""

import argparse
import sys
from textwrap import TextWrapper

from PIL import Image, ImageDraw, ImageFont

WIDTH, HEIGHT = 480, 320

# Waveshare35lcd.layout() positions (see docstring).
LAYOUT = {
    "face": (110, 100),
    "name": (10, 30),
    "channel": (0, 0),
    "aps": (80, 0),
    "uptime": (400, 0),
    "line1": [0, 14, 480, 14],
    "line2": [0, 300, 480, 300],
    "friend_face": (0, 220),
    "friend_name": (50, 225),
    "shakes": (10, 300),
    "mode": (440, 300),
    "status": (80, 200),
}
STATUS_MAX_CHARS = 100  # layout()['status']['max'], wrap width in characters

FONT_PATHS = {
    "mono": [
        "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
        "DejaVuSansMono",
        "DejaVuSansMono.ttf",
    ],
    "mono_bold": [
        "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",
        "DejaVuSansMono-Bold",
        "DejaVuSansMono-Bold.ttf",
    ],
}


def load_font(kind, size):
    for path in FONT_PATHS[kind]:
        try:
            return ImageFont.truetype(path, size=size)
        except OSError:
            continue
    raise SystemExit(f"could not load {kind} font at size {size}")


def fonts():
    # fonts.setup(12, 10, 12, 70, 25, 9):
    #   bold=12, bold_small=10, medium=12, huge=70, bold_big=25, small=9
    return {
        "bold": load_font("mono_bold", 12),
        "bold_small": load_font("mono_bold", 10),
        "medium": load_font("mono", 12),
        "huge": load_font("mono_bold", 70),
        "bold_big": load_font("mono_bold", 25),
        "small": load_font("mono", 9),
    }


def render(args):
    fg, bg = ((255, 255, 255), (0, 0, 0)) if args.invert else ((0, 0, 0), (255, 255, 255))
    img = Image.new("RGB", (WIDTH, HEIGHT), bg)
    draw = ImageDraw.Draw(img)
    f = fonts()
    boxes = {}  # element name -> (x0, y0, x1, y1), for --check

    def text(name, xy, value, font):
        if value is None or value == "":
            return
        draw.text(xy, value, font=font, fill=fg)
        boxes[name] = draw.textbbox(xy, value, font=font)

    def labeled(name, xy, label, value):
        # components.LabeledValue.draw(), replicated exactly.
        text(name + "_label", xy, label, f["bold"])
        value_xy = (xy[0] + 5 + 5 * len(label), xy[1])
        text(name + "_value", value_xy, value, f["medium"])
        parts = [boxes[k] for k in (name + "_label", name + "_value") if k in boxes]
        boxes[name] = (
            min(b[0] for b in parts), min(b[1] for b in parts),
            max(b[2] for b in parts), max(b[3] for b in parts),
        )

    # Top bar: channel / APs / uptime, then line1.
    labeled("channel", LAYOUT["channel"], "CH", args.channel)
    labeled("aps", LAYOUT["aps"], "APS", args.aps)
    labeled("uptime", LAYOUT["uptime"], "UP", args.uptime)
    draw.line(LAYOUT["line1"], fill=fg, width=1)

    # Name, face, status.
    text("name", LAYOUT["name"], f"{args.name}>", f["bold"])
    text("face", LAYOUT["face"], args.face, f["huge"])
    wrapped = "\n".join(
        TextWrapper(width=STATUS_MAX_CHARS, replace_whitespace=False).wrap(args.status)
    )
    text("status", LAYOUT["status"], wrapped, f["medium"])

    # Friend (peer) slot, empty when solo, as in view.py.
    text("friend_face", LAYOUT["friend_face"], args.friend_face, f["bold"])
    text("friend_name", LAYOUT["friend_name"], args.friend_name, f["bold_small"])

    # Bottom bar: line2, handshakes, mode.
    draw.line(LAYOUT["line2"], fill=fg, width=1)
    labeled("shakes", LAYOUT["shakes"], "PWND ", args.shakes)
    text("mode", LAYOUT["mode"], args.mode, f["bold"])

    return img, boxes


def check(img, boxes):
    """Assert canvas size/mode, every element on-canvas, no element overlap."""
    errors = []
    if img.size != (WIDTH, HEIGHT):
        errors.append(f"size {img.size} != {(WIDTH, HEIGHT)}")
    if img.mode != "RGB":
        errors.append(f"mode {img.mode!r} != 'RGB'")

    # Top-level elements only; *_label/*_value are parts of their parent and
    # LabeledValue's fixed 5px/char spacing makes them touch by design.
    top = {k: v for k, v in boxes.items()
           if not k.endswith(("_label", "_value"))}
    for name, (x0, y0, x1, y1) in sorted(top.items()):
        if x0 < 0 or y0 < 0 or x1 > WIDTH or y1 > HEIGHT:
            errors.append(
                f"{name} bbox {(x0, y0, x1, y1)} leaves {WIDTH}x{HEIGHT} canvas "
                f"(status lines over ~55 chars overflow: wrap max is "
                f"{STATUS_MAX_CHARS} chars at x={LAYOUT['status'][0]})"
            )
    names = sorted(top)
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            ax0, ay0, ax1, ay1 = top[a]
            bx0, by0, bx1, by1 = top[b]
            if ax0 < bx1 and bx0 < ax1 and ay0 < by1 and by0 < ay1:
                errors.append(f"{a} {top[a]} overlaps {b} {top[b]}")
    return errors


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--out", default="/tmp/pwnagotchi-tft-preview.png")
    p.add_argument("--check", action="store_true",
                   help="assert 480x320 RGB, all text on-canvas, no overlaps")
    p.add_argument("--invert", action="store_true", help="white on black")
    p.add_argument("--name", default="pwnagotchi")
    p.add_argument("--face", default="(◕‿‿◕)")  # faces.AWAKE
    p.add_argument("--status",
                   default="Looking around... 12 APs nearby, none pwnd yet.")
    p.add_argument("--channel", default="06")
    p.add_argument("--aps", default="12 (34)")
    p.add_argument("--uptime", default="01:23:45")
    p.add_argument("--shakes", default="3 (17)")
    p.add_argument("--mode", default="AUTO")
    p.add_argument("--friend-face", default="")
    p.add_argument("--friend-name", default="")
    args = p.parse_args(argv)

    img, boxes = render(args)
    img.save(args.out, format="PNG")
    print(f"wrote {args.out}: {img.size[0]}x{img.size[1]} {img.mode}")

    if args.check:
        # Re-open from disk so the assertion covers the saved file, not
        # just the in-memory image.
        with Image.open(args.out) as saved:
            errors = check(saved, boxes)
        for name, bbox in sorted(boxes.items()):
            print(f"  {name:14s} {bbox}")
        if errors:
            for err in errors:
                print(f"CHECK FAIL: {err}", file=sys.stderr)
            return 1
        print("check ok: 480x320 RGB, all elements on-canvas, no overlaps")
    return 0


if __name__ == "__main__":
    sys.exit(main())
