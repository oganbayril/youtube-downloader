"""Colors, fonts and widgets shared by the app's windows. Every color is a (light mode, dark mode) pair."""
import functools

import customtkinter as tk
from PIL import Image, ImageDraw

BACKGROUND = ("#f4f4f5", "#17181b")
CARD = ("#ffffff", "#212327")
FIELD = ("#f0f0f2", "#2a2d32")
LINE = ("#d3d5da", "#3a3e45")
TEXT = ("#1b1c1f", "#f2f3f5")
DIM_TEXT = ("#5c6068", "#a3a8b0")
BUTTON = ("#e2e3e7", "#30343a")
BUTTON_HOVER = ("#d3d5da", "#3d4249")
ACCENT = ("#cf2e34", "#d9343a")
ACCENT_HOVER = ("#ad2329", "#b9282e")
ACCENT_SOFT = ("#fbe6e7", "#3a2225")
SWITCH_OFF = ("#c4c7cd", "#4a4f57")
SWITCH_KNOB = ("#6b7079", "#ffffff")
WHITE = "#ffffff"

# Characters of "Segoe MDL2 Assets", the icon font that comes with Windows
ICON_DOWNLOAD = "\uE896"
ICON_VIDEO = "\uE714"
ICON_CHECK = "\uE73E"
ICON_WARNING = "\uE7BA"


@functools.cache
def font(size=13, bold=False):
    return tk.CTkFont("Segoe UI", size, "bold" if bold else "normal")


@functools.cache
def icon_font(size):
    return tk.CTkFont("Segoe MDL2 Assets", size)


def label(master, text="", size=13, bold=False, color=TEXT, **options):
    return tk.CTkLabel(master, text=text, font=font(size, bold), text_color=color, **options)


def icon(master, character, size=16, color=DIM_TEXT):
    return tk.CTkLabel(master, text=character, font=icon_font(size), text_color=color)


def button_colors(accent):
    if accent:
        return {"fg_color": ACCENT, "hover_color": ACCENT_HOVER, "text_color": WHITE}
    return {"fg_color": BUTTON, "hover_color": BUTTON_HOVER, "text_color": TEXT}


def button(master, text, command, accent=False, width=84, height=34, **options):
    return tk.CTkButton(
        master, text=text, command=command, width=width, height=height, corner_radius=8,
        font=font(13, accent), text_color_disabled=DIM_TEXT, **button_colors(accent), **options,
    )


def entry(master, size=13, **options):
    return tk.CTkEntry(
        master, font=font(size), fg_color=FIELD, border_color=LINE, border_width=1, text_color=TEXT,
        placeholder_text_color=DIM_TEXT, **options,
    )


def switch(master, text, command=None):
    return tk.CTkSwitch(
        master, text=text, command=command, font=font(12), text_color=DIM_TEXT, progress_color=ACCENT,
        fg_color=SWITCH_OFF, button_color=SWITCH_KNOB, button_hover_color=SWITCH_KNOB, switch_width=34, switch_height=18,
    )


def progress_bar(master, **options):
    return tk.CTkProgressBar(master, height=10, corner_radius=5, fg_color=FIELD, progress_color=ACCENT, **options)


def segmented(master, values, command):
    return tk.CTkSegmentedButton(
        master, values=values, command=command, font=font(13, True), height=32, corner_radius=8,
        fg_color=BUTTON, unselected_color=BUTTON, unselected_hover_color=BUTTON_HOVER,
        selected_color=ACCENT, selected_hover_color=ACCENT_HOVER, text_color=TEXT,
    )


def rounded_image(image, box, radius=10):
    """Fit a picture into a box and round its corners. It's kept at twice the size to stay sharp on scaled displays."""
    scale = min(box[0] / image.width, box[1] / image.height)
    size = max(round(image.width * scale), 1), max(round(image.height * scale), 1)
    image = image.convert("RGB").resize((size[0] * 2, size[1] * 2), Image.Resampling.LANCZOS)
    mask = Image.new("L", image.size, 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, image.width - 1, image.height - 1), radius * 2, fill=255)
    image.putalpha(mask)
    return tk.CTkImage(image, size=size)
