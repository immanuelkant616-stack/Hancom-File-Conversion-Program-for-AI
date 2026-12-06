"""Windows desktop workflow for importing and exporting TR files.

Three steps across the top: ① drop the original (HWP·HWPX·PDF), ② hand the AI the
manuscript TR made (원고.md, or AI용.md for the JSON route), ③ drop what the AI returned.
Below: the edited Hangul file, all Hangul results of the batch, and the activity log.
"""

import os
import queue
import re
import threading
import tkinter as tk
import traceback
from collections import deque
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, font, messagebox, ttk

from tr_batch import save_copy, write_bundle
from tr_core import AI_DOCUMENT, FORMATS, TEXT_DOCUMENT
from tr_drag import DropReceiver, drag_file
from tr_history import show_project_history
from tr_manuscript import MANUSCRIPT, LargeDeletion
from tr_results import ResultPanel
from tr_surface import card_face, card_photo
from tr_workflow import (EDIT_TYPES, IMAGE_TYPES, add_images, candidate_paths, export_dropped, finish_edit,
                         manuscript_document, pdf_conversion, prepare_edit, project_metadata, project_outputs,
                         projects_folder, text_document, windows_filename)


BACKGROUND = "#F2F3F7"
SURFACE = "#FFFFFF"
SUNKEN = "#F5F6FA"
BORDER = "#E0E3EA"
TEXT = "#1B2130"
MUTED = "#667085"
FAINT = "#A0A7B8"
ACCENT = "#4256D6"
ACCENT_DARK = "#2F3FAF"
ACCENT_SOFT = "#ECEFFD"
HOVER = "#E6E9F1"
SUCCESS = "#1E7A56"
ERROR = "#C03A3A"
WARNING = "#B25E09"
SHADOW = 7
THUMB = ("#CDD2DD", "#B4BBCB", "#98A1B5")     # scrollbar thumb: resting, hover, pressed

DEFAULT_WIDTH = 1200
DEFAULT_HEIGHT = 820
MIN_WIDTH = 980
RESULT_COLORS = {
    "background": BACKGROUND, "paper": SURFACE, "white": SUNKEN, "text": TEXT, "muted": MUTED,
    "lavender": ACCENT_SOFT, "border": BORDER, "accent": ACCENT, "accent_dark": ACCENT_DARK,
}
MARKDOWN_TABS = (
    (MANUSCRIPT, "원고.md", "AI에게 첨부하고, 고쳐 돌려받은 원고를 ③에 놓으세요."),
    (AI_DOCUMENT, "AI용.md", "편집 JSON 방식: AI가 편집 명령(JSON)을 돌려줍니다."),
    (TEXT_DOCUMENT, "텍스트.md", "서식 없이 글만 읽을 때 쓰는 파일입니다."),
)
AI_REQUEST = (
    "첨부한 「원고.md」는 한글 문서를 TR 원고 형식으로 옮긴 것입니다. 파일 맨 위 안내를 지키면서 아래 요청대로 고쳐 주세요. "
    "줄 끝의 {#…} 표지는 지우거나 바꾸지 말고, 새로 넣는 문단에는 모양이 같아야 할 문단의 표지를 {+…}로 붙여 주세요. "
    "글만 바꿀 때는 [글]{.c12 .s8}처럼 붙어 있는 서식 표지를 남겨 주세요. 스타일·문단 모양·글꼴·크기·메모를 고칠 때는 원고 맨 아래 tr-edit 배열을 사용하세요. "
    "다 고친 뒤에는 맨 위 안내와 「TR 원고 끝」 줄까지 포함한 원고 전체를, 고치지 않은 부분도 줄이지 말고 .md 파일로 돌려주세요.\n\n"
    "[요청]\n"
)
KEPT_SUFFIXES = FORMATS | {".md", ".json", ".pdf", ".zip"}


def screen_fonts(root):
    families = set(font.families(root))
    family = next((name for name in ("Pretendard", "Noto Sans KR", "맑은 고딕", "나눔고딕")
                   if name in families), font.nametofont("TkDefaultFont", root=root).actual("family"))
    semibold = "Pretendard SemiBold" if family == "Pretendard" and "Pretendard SemiBold" in families else None
    roles = {
        "heading": (17, True), "card": (12, True), "label": (10, True), "body": (10, False),
        "hint": (9, False), "mark": (12, True), "step": (9, True),
    }
    return {role: font.Font(root, family=semibold if strong and semibold else family, size=size,
                            weight="bold" if strong and not semibold else "normal")
            for role, (size, strong) in roles.items()}


def setup_styles(root):
    """One quiet ttk look for every window of TR: slim scrollbars, borderless lists."""
    style = ttk.Style(root)
    style.theme_use("clam")
    thumb, thumb_hover, thumb_pressed = THUMB
    for orient, sticky in (("Vertical", "ns"), ("Horizontal", "ew")):
        style.layout(f"{orient}.TScrollbar", [(f"{orient}.Scrollbar.trough", {"sticky": sticky, "children": [
            (f"{orient}.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"})]})])
    for name, trough in (("TScrollbar", SUNKEN), ("TR.Vertical.TScrollbar", SURFACE)):
        style.configure(name, troughcolor=trough, background=thumb, bordercolor=trough, lightcolor=thumb,
                        darkcolor=thumb, gripsize=0, arrowsize=8, relief="flat")
        style.map(name, background=[("pressed", thumb_pressed), ("active", thumb_hover)],
                  lightcolor=[("pressed", thumb_pressed), ("active", thumb_hover)],
                  darkcolor=[("pressed", thumb_pressed), ("active", thumb_hover)])
    # Nothing to scroll: the same scrollbar with its thumb painted in the trough colour.
    for name, trough in (("TRIdle.Vertical.TScrollbar", SUNKEN), ("TRIdleLog.Vertical.TScrollbar", SURFACE)):
        style.configure(name, troughcolor=trough, background=trough, bordercolor=trough, lightcolor=trough,
                        darkcolor=trough, gripsize=0, arrowsize=8, relief="flat")
        style.map(name, background=[], lightcolor=[], darkcolor=[])
    style.layout("TRResults.Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
    return style


def restyle_history(window):
    """The history window keeps its layout; only its list and scrollbar take the new look."""
    style = ttk.Style(window)
    thumb, thumb_hover, thumb_pressed = THUMB
    style.configure("TRHistory.Vertical.TScrollbar", background=thumb, lightcolor=thumb, darkcolor=thumb,
                    troughcolor=SUNKEN, bordercolor=SUNKEN, arrowsize=8, gripsize=0)
    style.map("TRHistory.Vertical.TScrollbar", background=[("pressed", thumb_pressed), ("active", thumb_hover)],
              lightcolor=[("pressed", thumb_pressed), ("active", thumb_hover)],
              darkcolor=[("pressed", thumb_pressed), ("active", thumb_hover)])
    style.layout("TRHistory.Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
    tint_title_bar(window)


def quiet_scrollbar(scrollbar, idle_style):
    """yscrollcommand that hides the thumb while everything fits (no layout change, no flicker)."""
    busy_style = str(scrollbar.cget("style")) or "Vertical.TScrollbar"

    def set_view(first, last):
        scrollbar.set(first, last)
        idle = float(first) <= 0.0 and float(last) >= 1.0
        scrollbar.configure(style=idle_style if idle else busy_style)
    return set_view


def tint_title_bar(root, color=BACKGROUND, text=TEXT):
    """Windows 11 paints the title bar in the window's own colour; older Windows ignore it."""
    try:
        import ctypes
        root.update_idletasks()
        window = ctypes.windll.user32.GetParent(root.winfo_id()) or root.winfo_id()
        for attribute, value in ((35, color), (36, text)):     # DWMWA_CAPTION_COLOR, DWMWA_TEXT_COLOR
            red, green, blue = (int(value[index:index + 2], 16) for index in (1, 3, 5))
            colorref = ctypes.c_uint(red | green << 8 | blue << 16)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(window, attribute, ctypes.byref(colorref),
                                                      ctypes.sizeof(colorref))
    except (AttributeError, OSError, ValueError, tk.TclError):
        pass


def fit_text(text_font, text, width):
    """Shorten text to a width, keeping a recognizable file extension."""
    if text_font.measure(text) <= width:
        return text
    suffix = Path(text).suffix
    tail = "…" + (suffix if suffix.lower() in KEPT_SUFFIXES else "")
    for length in range(len(text) - 1, 0, -1):
        clipped = text[:length].rstrip() + tail
        if text_font.measure(clipped) <= width:
            return clipped
    return tail


def draw_icon(canvas, kind, x, y, ink, tags):
    line = {"fill": ink, "width": 2, "capstyle": "round", "joinstyle": "round", "tags": tags}
    if kind == "source":                        # into the tray
        canvas.create_line(x, y - 10, x, y + 3, **line)
        canvas.create_line(x - 5, y - 2, x, y + 3, x + 5, y - 2, **line)
        canvas.create_line(x - 9, y + 3, x - 9, y + 9, x + 9, y + 9, x + 9, y + 3, **line)
        return
    # a page
    canvas.create_line(x - 7, y + 10, x - 7, y - 10, x + 3, y - 10, x + 8, y - 5, x + 8, y + 10,
                       x - 7, y + 10, **line)
    canvas.create_line(x + 3, y - 10, x + 3, y - 5, x + 8, y - 5, **line)
    if kind == "edit":                          # a pen across the page
        canvas.create_line(x - 3, y + 6, x + 11, y - 8, fill=ink, width=3, capstyle="round", tags=tags)
        canvas.create_line(x - 5, y + 8, x - 3, y + 6, fill=ink, width=2, tags=tags)
    elif kind == "done":                        # a check
        canvas.create_line(x - 3, y + 2, x, y + 5, x + 5, y - 1, **line)
    else:                                       # lines of text
        for offset in (-2, 2, 6):
            canvas.create_line(x - 3, y + offset, x + 4, y + offset, fill=ink, width=1, tags=tags)


class Surface(tk.Canvas):
    """A canvas that paints a rounded card (hairline border, soft shadow) behind its content."""

    def __init__(self, parent, *, fill=SURFACE, border=BORDER, radius=14, shadow=SHADOW, **options):
        super().__init__(parent, background=BACKGROUND, highlightthickness=0, borderwidth=0, **options)
        self.fill, self.border, self.radius, self.shadow = fill, border, radius, shadow
        self.photo = None
        self.photo_key = None
        self.timer = None
        self.images = {}
        self.bind("<Configure>", self.schedule, add="+")
        self.bind("<Destroy>", self.cancel, add="+")

    def schedule(self, _event=None):
        if self.timer is None:
            self.timer = self.after_idle(self.paint)

    def cancel(self, _event=None):
        if self.timer is not None:
            self.after_cancel(self.timer)
            self.timer = None

    def current_colors(self):
        return self.fill, self.border

    def paint(self):
        self.timer = None
        width, height = self.winfo_width(), self.winfo_height()
        if width < 30 or height < 30:
            return
        fill, border = self.current_colors()
        key = (width, height, fill, border)
        if key != self.photo_key:
            self.photo = card_photo(self, width, height, fill, border=border, radius=self.radius, shadow=self.shadow)
            self.photo_key = key
        self.delete("surface", "content")
        self.create_image(0, 0, anchor="nw", image=self.photo, tags=("surface",))
        self.tag_lower("surface")
        self.draw(*card_face(width, height, self.shadow))

    def draw(self, left, top, right, bottom):
        pass

    def pill(self, x0, y0, x1, y1, fill, *, border=None, radius=None, tags=("content",)):
        width, height = max(2, round(x1 - x0)), max(2, round(y1 - y0))
        key = (width, height, fill, border, radius)
        image = self.images.get(key)
        if image is None:
            image = card_photo(self, width, height, fill, border=border,
                               radius=height / 2 if radius is None else radius, shadow=0)
            self.images[key] = image
        return self.create_image(round(x0), round(y0), anchor="nw", image=image, tags=tags)

    def badge(self, x, y, number, fonts, size=22):
        self.pill(x, y, x + size, y + size, ACCENT)
        self.create_text(x + size / 2, y + size / 2, text=str(number), font=fonts["step"], fill="#FFFFFF",
                         tags=("content",))


class Panel(Surface):
    """A card holding ordinary widgets in .body."""

    def __init__(self, parent, *, padding=16, expand=False, **options):
        super().__init__(parent, **options)
        self.padding, self.expand = padding, expand
        self.body = tk.Frame(self, background=self.fill)
        self.window = self.create_window(0, 0, anchor="nw", window=self.body)

    def draw(self, left, top, right, bottom):
        pad = self.padding
        self.coords(self.window, left + pad, top + pad)
        options = {"width": max(10, right - left - 2 * pad)}
        if self.expand:
            options["height"] = max(10, bottom - top - 2 * pad)
        self.itemconfigure(self.window, **options)

    def fit(self):
        """Ask for the height the body needs (non-expanding panels)."""
        self.body.update_idletasks()
        left, top, right, bottom = card_face(200, 200, self.shadow)
        self.configure(height=self.body.winfo_reqheight() + 2 * self.padding + 200 - (bottom - top))


class DropCard(Surface):
    """A numbered step that takes dropped files or a click."""

    def __init__(self, parent, step, caption, icon, click, *, fonts):
        super().__init__(parent, width=300, height=214, takefocus=True)
        self.step, self.caption, self.icon, self.click, self.fonts = step, caption, icon, click, fonts
        self.title = self.detail = self.hint = ""
        self.ready = False
        self.enabled = False
        self.hover = False
        self.bind("<Enter>", lambda _event: self.set_hover(True))
        self.bind("<Leave>", lambda _event: self.set_hover(False))
        self.bind("<FocusIn>", self.schedule)
        self.bind("<FocusOut>", self.schedule)
        self.bind("<ButtonPress-1>", lambda _event: self.focus_set() if self.enabled else None)
        self.bind("<ButtonRelease-1>", self.release)
        self.bind("<Return>", self.activate)
        self.bind("<space>", self.activate)

    def update_card(self, title, detail, hint, enabled, *, ready=False):
        changed = (title, detail, hint, enabled, ready) != (self.title, self.detail, self.hint, self.enabled, self.ready)
        self.title, self.detail, self.hint, self.enabled, self.ready = title, detail, hint, enabled, ready
        self.configure(cursor="hand2" if enabled else "arrow")
        if changed:
            self.schedule()

    def set_hover(self, state):
        self.hover = state
        self.schedule()

    def release(self, event):
        if 0 <= event.x < self.winfo_width() and 0 <= event.y < self.winfo_height():
            self.activate()

    def activate(self, _event=None):
        if self.enabled:
            self.click()
        return "break"

    def current_colors(self):
        active = self.enabled and (self.hover or self.focus_get() == self)
        return SURFACE, ACCENT if active else BORDER

    def draw(self, left, top, right, bottom):
        fonts = self.fonts
        x, y = left + 20, top + 18
        self.badge(x, y, self.step, fonts)
        self.create_text(x + 31, y + 11, text=self.caption, anchor="w", font=fonts["label"], fill=TEXT,
                         tags=("content",))
        tile = y + 40
        self.pill(x, tile, x + 46, tile + 46, ACCENT_SOFT, radius=13)
        draw_icon(self, self.icon, x + 23, tile + 23, ACCENT_DARK if self.enabled else FAINT, ("content",))
        text_x = x + 62
        width = max(60, right - text_x - 18)
        title = self.create_text(text_x, tile - 1, text=self.title, anchor="nw", font=fonts["card"],
                                 fill=TEXT, width=width, tags=("content",))
        line = fonts["body"].metrics("linespace")
        chip_top = max(self.bbox(title)[3] + 9, tile + 30)
        detail = fit_text(fonts["body"], self.detail, width - 18)
        chip_right = text_x + fonts["body"].measure(detail) + 18
        self.pill(text_x, chip_top, chip_right, chip_top + line + 8, ACCENT_SOFT if self.ready else SUNKEN,
                  border=None if self.ready else BORDER, radius=8)
        self.create_text(text_x + 9, chip_top + (line + 8) / 2, text=detail, anchor="w", font=fonts["body"],
                         fill=ACCENT_DARK if self.ready else MUTED, tags=("content",))
        self.create_text(text_x, chip_top + line + 17, text=self.hint, anchor="nw", font=fonts["hint"],
                         fill=MUTED, width=width, tags=("content",))


class ResultCard(Surface):
    """The edited Hangul file: open it, save a copy, or drag it out."""

    def __init__(self, parent, open_result, get_path, drag, save, *, fonts):
        super().__init__(parent, height=100, takefocus=True)
        self.open_result, self.get_path, self.drag, self.save, self.fonts = open_result, get_path, drag, save, fonts
        self.title = "편집된 한글 파일"
        self.open_label = "편집본 열기"
        self.detail = self.hint = ""
        self.enabled = False
        self.hover = False
        self.press = None
        self.save_area = None
        self.bind("<Enter>", lambda _event: self.set_hover(True))
        self.bind("<Leave>", lambda _event: self.set_hover(False))
        self.bind("<ButtonPress-1>", self.mouse_down)
        self.bind("<B1-Motion>", self.mouse_motion)
        self.bind("<ButtonRelease-1>", self.mouse_up)
        self.bind("<Return>", self.activate)
        self.bind("<FocusIn>", self.schedule)
        self.bind("<FocusOut>", self.schedule)

    def update_card(self, detail, hint, enabled):
        self.detail, self.hint, self.enabled = detail, hint, enabled
        self.configure(cursor="hand2" if enabled else "arrow")
        self.schedule()

    def set_hover(self, state):
        self.hover = state
        self.schedule()

    def mouse_down(self, event):
        if self.enabled:
            self.focus_set()
            self.press = (event.x_root, event.y_root)

    def mouse_motion(self, event):
        if self.press is None or self.drag is None:
            return
        x, y = self.press
        if max(abs(event.x_root - x), abs(event.y_root - y)) < 7:
            return
        self.press = None
        path = self.get_path()
        if path is not None:
            self.drag(path)

    def mouse_up(self, event):
        pressed = self.press is not None
        self.press = None
        if pressed and self.save_area is not None:
            left, top, right, bottom = self.save_area
            if left <= event.x <= right and top <= event.y <= bottom:
                self.save()
                return
        if pressed and 0 <= event.x < self.winfo_width() and 0 <= event.y < self.winfo_height():
            self.activate()

    def activate(self, _event=None):
        if self.enabled:
            self.open_result()
        return "break"

    def current_colors(self):
        active = self.enabled and (self.hover or self.focus_get() == self)
        return SURFACE, ACCENT if active else BORDER

    def draw(self, left, top, right, bottom):
        fonts = self.fonts
        ready = self.get_path() is not None
        middle = (top + bottom) / 2
        x = left + 20
        self.pill(x, middle - 23, x + 46, middle + 23, ACCENT_SOFT if ready else SUNKEN, radius=13)
        draw_icon(self, "done" if ready else "page", x + 23, middle, ACCENT_DARK if ready else FAINT, ("content",))
        self.save_area = None
        reserved = 24
        if ready:
            label = fonts["label"]
            height = label.metrics("linespace") + 16
            right_edge = right - 20
            for text, primary in ((self.open_label, True), ("한글 파일 저장", False)):
                width = label.measure(text) + 34
                x0 = right_edge - width
                self.pill(x0, middle - height / 2, right_edge, middle + height / 2,
                          ACCENT if primary else SURFACE, border=None if primary else BORDER, radius=10)
                self.create_text((x0 + right_edge) / 2, middle, text=text, font=label,
                                 fill="#FFFFFF" if primary else ACCENT_DARK, tags=("content",))
                if not primary:
                    self.save_area = (x0, middle - height / 2, right_edge, middle + height / 2)
                right_edge = x0 - 8
            reserved = right - right_edge + 12
        text_x = x + 62
        width = max(60, right - text_x - reserved)
        title_line = fonts["card"].metrics("linespace")
        body_line = fonts["body"].metrics("linespace")
        hint_line = fonts["hint"].metrics("linespace") if self.hint else 0
        y = middle - (title_line + body_line + hint_line + 6) / 2
        self.create_text(text_x, y, text=self.title, anchor="nw", font=fonts["card"], fill=TEXT, tags=("content",))
        y += title_line + 3
        self.create_text(text_x, y, text=fit_text(fonts["body"], self.detail, width), anchor="nw",
                         font=fonts["body"], fill=TEXT if ready else MUTED, tags=("content",))
        if self.hint:
            self.create_text(text_x, y + body_line + 3, text=fit_text(fonts["hint"], self.hint, width), anchor="nw",
                             font=fonts["hint"], fill=WARNING if "쪽 수" in self.hint else SUCCESS if self.hint.startswith("원고 비교") else MUTED,
                             tags=("content",))


class ConverterWindow:
    def __init__(self, root):
        self.root = root
        self.project = None
        self.output = None
        self.converted_pdf = None
        self.source_name = None
        self.job = None
        self.markdown_results = {}
        self.hancom_results = {}
        self.markdown_tab = MANUSCRIPT
        self.last_comparison = None
        self.last_page_note = None
        self.results = queue.SimpleQueue()
        self.progress_notes = queue.SimpleQueue()   # messages from the worker thread
        self.receiver = None
        self.history_window = None
        self.fonts = screen_fonts(root)
        setup_styles(root)

        root.title("TR · 문서 편집")
        root.configure(background=BACKGROUND)
        root.minsize(MIN_WIDTH, 480)
        root.geometry(f"{DEFAULT_WIDTH}x{DEFAULT_HEIGHT}")
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.rowconfigure(0, weight=1)
        root.columnconfigure(0, weight=1)

        self.frame = tk.Frame(root, background=BACKGROUND, padx=16, pady=12)
        self.frame.grid(sticky="nsew")
        self.frame.columnconfigure(0, weight=1)
        self.frame.rowconfigure(4, weight=1)
        self.build_header()
        self.build_steps()

        self.result_card = ResultCard(self.frame, lambda: self.open_file(self.output),
                                      lambda: self.output if self.job is None else None,
                                      self.send_result, self.save_result, fonts=self.fonts)
        self.result_card.grid(row=2, column=0, sticky="ew")
        results = Panel(self.frame, padding=14)
        results.grid(row=3, column=0, sticky="ew")
        results.body.columnconfigure(0, weight=1)
        self.hancom_panel = self.make_result_panel(results.body, "한글 파일 결과",
                                                   "변환하거나 편집한 한글 파일이 여기에 모입니다.", height=3)
        self.hancom_panel.grid(row=0, column=0, sticky="ew")
        self.build_activity()
        root.report_callback_exception = self.callback_error
        root.bind_all("<Control-v>", self.paste_edit)
        root.bind_all("<Control-V>", self.paste_edit)
        self.refresh()
        self.set_status("① 한글·PDF 원본을 놓으면 AI에게 줄 원고.md가 생깁니다. "
                        "③ AI가 고친 원고를 놓으면 원본 서식 그대로 한글 파일을 만듭니다.")
        root.update_idletasks()
        results.fit()
        self.steps_panel.fit()
        root.update_idletasks()
        minimum_height = max(660, self.frame.winfo_reqheight())
        root.minsize(MIN_WIDTH, minimum_height)
        root.geometry(f"{max(MIN_WIDTH, min(DEFAULT_WIDTH, root.winfo_screenwidth() - 36))}x"
                      f"{max(minimum_height, min(DEFAULT_HEIGHT, root.winfo_screenheight() - 80))}")
        tint_title_bar(root)
        try:
            self.receiver = DropReceiver(root, self.on_drop)
        except (OSError, RuntimeError) as error:
            self.set_status("끌어놓기를 시작할 수 없습니다. 카드를 클릭해 파일을 선택하세요.", "error")
            self.add_log(str(error), "error")

    # -- building
    def make_result_panel(self, parent, title, empty_text, height=4):
        panel = ResultPanel(parent, title, empty_text, fonts=self.fonts, colors=RESULT_COLORS,
                            open_file=self.open_file, drag_files=self.drag_selected, save_file=self.save_copy_of,
                            save_bundle=self.save_bundle, drag_bundle=self.drag_bundle, height=height)
        panel.configure(highlightthickness=0, padx=0, pady=0)
        panel.save_button.configure(background=SUNKEN, activebackground=HOVER, highlightthickness=0,
                                    padx=10, pady=3, cursor="hand2")
        for child in panel.tree.master.winfo_children():
            if isinstance(child, ttk.Scrollbar):
                panel.tree.configure(yscrollcommand=quiet_scrollbar(child, "TRIdle.Vertical.TScrollbar"))
        panel.zip_button.configure(padx=10, pady=3, highlightthickness=0, disabledforeground="#FFFFFF")
        update_buttons = panel.update_buttons

        def update_with_colors(event=None):
            update_buttons(event)
            panel.zip_button.configure(background=ACCENT if panel.paths else "#C3CAF2")

        panel.update_buttons = update_with_colors     # set_paths calls it after every change
        update_with_colors()
        return panel

    def flat_button(self, parent, text, command, *, background=BACKGROUND, strong=False):
        button = tk.Button(parent, text=text, command=command, font=self.fonts["label" if strong else "body"],
                           background=background, foreground=ACCENT_DARK if strong else TEXT,
                           activebackground=HOVER, activeforeground=ACCENT_DARK, relief="flat", borderwidth=0,
                           padx=12, pady=5, cursor="hand2", highlightthickness=0)
        button.bind("<Enter>", lambda _event: button.configure(background=HOVER))
        button.bind("<Leave>", lambda _event: button.configure(background=background))
        return button

    def build_header(self):
        bar = tk.Frame(self.frame, background=BACKGROUND)
        bar.grid(row=0, column=0, sticky="ew", padx=SHADOW, pady=(0, 6))
        bar.columnconfigure(1, weight=1)
        mark = tk.Canvas(bar, width=40, height=40, background=BACKGROUND, highlightthickness=0)
        self.mark_surface = card_photo(mark, 40, 40, ACCENT, radius=11)
        mark.create_image(0, 0, image=self.mark_surface, anchor="nw")
        mark.create_text(20, 20, text="TR", font=self.fonts["mark"], fill="#FFFFFF")
        mark.grid(row=0, column=0, rowspan=2, padx=(0, 12))
        tk.Label(bar, text="문서 편집", bg=BACKGROUND, fg=TEXT, font=self.fonts["heading"],
                 anchor="w").grid(row=0, column=1, sticky="sw")
        self.subtitle = tk.Label(bar, bg=BACKGROUND, fg=MUTED, font=self.fonts["hint"], anchor="w")
        self.subtitle.grid(row=1, column=1, sticky="nw")
        actions = tk.Frame(bar, background=BACKGROUND)
        actions.grid(row=0, column=2, rowspan=2, sticky="e")
        for column, (label, action) in enumerate((("붙여넣기  Ctrl+V", self.paste_edit),
                                                  ("작업 내역", self.open_history),
                                                  ("프로젝트 폴더", self.open_projects_folder))):
            self.flat_button(actions, label, action).grid(row=0, column=column, padx=(4, 0))

    def build_steps(self):
        steps = tk.Frame(self.frame, background=BACKGROUND)
        steps.grid(row=1, column=0, sticky="ew")
        for index in range(3):
            steps.columnconfigure(index, weight=1, uniform="steps")
        self.source_card = DropCard(steps, 1, "원본 넣기", "source", self.choose_source, fonts=self.fonts)
        self.edit_card = DropCard(steps, 3, "고친 원고 넣기", "edit", self.choose_edit, fonts=self.fonts)
        self.steps_panel = Panel(steps, padding=16, expand=True, height=214)
        self.build_markdown(self.steps_panel.body)
        self.source_card.grid(row=0, column=0, sticky="nsew")
        self.steps_panel.grid(row=0, column=1, sticky="nsew")
        self.edit_card.grid(row=0, column=2, sticky="nsew")

    def build_markdown(self, body):
        body.columnconfigure(0, weight=1)
        body.rowconfigure(1, weight=1)
        head = tk.Frame(body, background=SURFACE)
        head.grid(row=0, column=0, sticky="ew")
        head.columnconfigure(1, weight=1)
        badge = tk.Canvas(head, width=22, height=22, background=SURFACE, highlightthickness=0)
        self.badge_surface = card_photo(badge, 22, 22, ACCENT, radius=11)
        badge.create_image(0, 0, image=self.badge_surface, anchor="nw")
        badge.create_text(11, 11, text="2", font=self.fonts["step"], fill="#FFFFFF")
        badge.grid(row=0, column=0)
        tk.Label(head, text="AI에게 줄 원고", font=self.fonts["label"], background=SURFACE,
                 foreground=TEXT).grid(row=0, column=1, sticky="w", padx=(9, 0))
        tabs = tk.Frame(head, background=SUNKEN, highlightthickness=1, highlightbackground=BORDER)
        tabs.grid(row=0, column=2, sticky="e")
        self.tab_labels = {}
        for name, label, _ in MARKDOWN_TABS:
            tab = tk.Label(tabs, text=label, font=self.fonts["hint"], padx=9, pady=2, cursor="hand2")
            tab.pack(side="left", padx=1, pady=1)
            tab.bind("<Button-1>", lambda _event, name=name: self.select_markdown(name))
            self.tab_labels[name] = tab
        self.markdown_panel = self.make_result_panel(body, "", "원본을 넣으면 여기에 표시됩니다.", height=3)
        self.markdown_panel.grid(row=1, column=0, sticky="nsew", pady=(8, 0))
        foot = tk.Frame(body, background=SURFACE)
        foot.grid(row=2, column=0, sticky="ew", pady=(6, 0))
        foot.columnconfigure(0, weight=1)
        self.markdown_hint = tk.Label(foot, font=self.fonts["hint"], background=SURFACE, foreground=MUTED,
                                      anchor="w", justify="left")
        self.markdown_hint.grid(row=0, column=0, sticky="ew")
        foot.bind("<Configure>", lambda event: self.markdown_hint.configure(wraplength=max(80, event.width - 120)))
        self.flat_button(foot, "AI 요청문 복사", self.copy_request, background=SURFACE,
                         strong=True).grid(row=0, column=1, sticky="e")
        self.select_markdown(MANUSCRIPT)

    def build_activity(self):
        panel = Panel(self.frame, padding=16, expand=True, height=180)
        panel.grid(row=4, column=0, sticky="nsew")
        body = panel.body
        body.columnconfigure(0, weight=1)
        body.rowconfigure(3, weight=1)
        tk.Label(body, text="작업 기록", background=SURFACE, foreground=TEXT,
                 font=self.fonts["label"]).grid(row=0, column=0, sticky="w")
        self.status = tk.Label(body, background=SURFACE, foreground=MUTED, font=self.fonts["body"],
                               anchor="nw", justify="left")
        self.status.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(3, 6))
        style = ttk.Style(self.root)
        style.configure("TR.Horizontal.TProgressbar", background=ACCENT, thickness=4,
                        troughcolor=ACCENT_SOFT, bordercolor=ACCENT_SOFT, lightcolor=ACCENT, darkcolor=ACCENT)
        track = tk.Frame(body, background=ACCENT_SOFT, height=4)
        track.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(0, 7))
        track.grid_propagate(False)
        track.rowconfigure(0, weight=1)
        track.columnconfigure(0, weight=1)
        self.progress = ttk.Progressbar(track, mode="determinate", style="TR.Horizontal.TProgressbar")
        self.progress.grid(sticky="nsew")
        self.log = tk.Text(body, height=3, width=1, wrap="word", state="disabled",
                           background=SURFACE, foreground=MUTED, font=self.fonts["hint"], spacing1=2, spacing3=3,
                           selectbackground=ACCENT_SOFT, selectforeground=TEXT, borderwidth=0,
                           highlightthickness=0, padx=2, pady=1)
        self.log.grid(row=3, column=0, sticky="nsew")
        self.log.tag_configure("time", foreground=FAINT)
        self.log.tag_configure("error", foreground=ERROR)
        self.log.tag_configure("ok", foreground=SUCCESS)
        self.log.tag_configure("busy", foreground=ACCENT_DARK)
        self.log.tag_configure("warn", foreground=WARNING)
        scroll = ttk.Scrollbar(body, orient="vertical", command=self.log.yview, style="TR.Vertical.TScrollbar")
        self.log.configure(yscrollcommand=quiet_scrollbar(scroll, "TRIdleLog.Vertical.TScrollbar"))
        scroll.grid(row=3, column=1, sticky="ns")
        body.bind("<Configure>", lambda event: self.status.configure(wraplength=max(100, event.width - 10)))

    # -- state
    def refresh(self):
        idle = self.job is None
        result = self.result_card.get_path()
        self.source_card.update_card("한글·PDF 파일을 끌어 놓으세요", self.source_name or "HWP · HWPX · PDF",
                                     "끌어놓기 · 클릭해서 선택 · 여러 개 가능", idle,
                                     ready=self.source_name is not None)
        self.edit_card.update_card("AI가 고친 원고를 놓으세요", "원고.md · 편집.json · 편집.zip",
                                   "끌어놓기 · 클릭 · Ctrl+V 붙여넣기", idle)
        converted = result is not None and result == self.converted_pdf
        self.result_card.title = "PDF에서 변환한 한글 파일" if converted else "편집된 한글 파일"
        self.result_card.open_label = "한글에서 열기" if converted else "편집본 열기"
        placeholder = "편집본을 저장하는 중입니다" if self.job == "apply" else "고친 원고나 편집 JSON을 놓으면 저장됩니다"
        if converted:
            hint = "끌어서 다른 폴더로 · AI로 고치려면 ②의 원고.md를 첨부하세요"
        elif result is not None:
            hint = " · ".join(note for note in (self.last_comparison, self.last_page_note) if note)                 or "끌어서 다른 폴더로 옮길 수 있습니다"
        else:
            hint = ""
        self.result_card.update_card(result.name if result else placeholder, hint, result is not None)
        self.markdown_panel.set_paths(path for path in self.markdown_results
                                      if path.name == self.markdown_tab and path.is_file())
        self.hancom_panel.set_paths(path for path in self.hancom_results if path.is_file())
        if self.project is not None:
            self.subtitle.configure(text=f"프로젝트 · {self.project.name}")
        else:
            self.subtitle.configure(text="한글 양식은 그대로 두고, 내용은 AI와 함께 고칩니다")

    def select_markdown(self, name):
        self.markdown_tab = name
        for tab_name, tab in self.tab_labels.items():
            selected = tab_name == name
            tab.configure(background=SURFACE if selected else SUNKEN,
                          foreground=ACCENT_DARK if selected else MUTED,
                          font=self.fonts["label" if selected else "hint"])
        self.markdown_hint.configure(text=next(tip for tab_name, _, tip in MARKDOWN_TABS if tab_name == name))
        if hasattr(self, "result_card"):
            self.refresh()

    def copy_request(self):
        self.root.clipboard_clear()
        self.root.clipboard_append(AI_REQUEST)
        self.set_status("AI 요청문을 복사했습니다. AI 대화창에 원고.md를 첨부하고 붙여 넣은 뒤 [요청] 아래에 원하는 수정을 적으세요.", "ok")
        self.add_log("AI 요청문을 클립보드에 복사했습니다.", "ok")

    # -- input
    def choose_source(self):
        selected = filedialog.askopenfilenames(parent=self.root, title="원본 파일 첨부",
                                                filetypes=[("한글 문서 또는 PDF", "*.hwp *.hwpx *.pdf")])
        if selected:
            self.on_drop(tuple(map(Path, selected)))

    def choose_edit(self):
        selected = filedialog.askopenfilenames(
            parent=self.root, title="AI가 고친 원고 또는 편집 JSON (그림도 함께 고를 수 있습니다)",
            filetypes=[("고친 원고·편집 파일과 그림", "*.md *.json *.zip *.txt *.png *.jpg *.jpeg"), ("모든 파일", "*.*")])
        if selected:
            self.on_drop(tuple(Path(item) for item in selected))

    def on_drop(self, paths, _x=None, _y=None):
        if self.job is not None:
            self.add_log("진행 중인 변환이 끝나면 다음 파일을 놓아 주세요.")
            return
        paths = list(dict.fromkeys(map(Path, paths)))
        if not paths:
            return
        if len(paths) == 1 and paths[0].is_dir():
            if project_metadata(paths[0]):
                self.load_project(paths[0].resolve())
            else:
                self.report_error("TR 프로젝트 폴더가 아닙니다. 한컴 파일이나 고친 원고를 놓아 주세요.")
            return
        documents = [path for path in paths if path.suffix.lower() in FORMATS | {".pdf"}]
        edits = [path for path in paths if path.suffix.lower() in EDIT_TYPES]
        images = [path for path in paths if path.suffix.lower() in IMAGE_TYPES]
        others = [path for path in paths if path not in documents + edits + images]
        if others:
            self.report_error(f"TR이 다룰 수 없는 파일입니다. {others[0].name}  "
                              "한컴 파일·PDF, 고친 원고(.md)·편집 JSON·ZIP, PNG·JPEG 그림을 놓아 주세요.")
        elif documents:
            if edits or images:
                self.report_error("원본 파일과 편집 파일·그림은 따로 넣어 주세요.")
            else:
                self.start_batch("export", documents)
        elif edits:
            if len(edits) > 1 and images:
                self.report_error("편집 파일을 여러 개 넣을 때는 원고·JSON과 해당 그림을 파일별로 ZIP에 묶어 주세요.")
            else:
                self.start_batch("apply", edits, images=images)
        elif images:
            self.add_project_images(images)

    def add_project_images(self, images):
        if self.project is None:
            self.report_error("그림을 넣을 프로젝트가 없습니다. 먼저 한컴 파일을 놓거나 작업 내역에서 프로젝트를 여세요.")
            return
        try:
            names = add_images(images, self.project)
        except (OSError, ValueError) as error:
            self.report_error(str(error))
            return
        self.set_status("그림을 프로젝트의 assets 폴더에 넣었습니다. AI에게 파일명을 알려 주세요.", "ok")
        self.add_log(f"assets에 추가 · {', '.join(names)}", "ok")

    def paste_edit(self, _event=None):
        if self.job is not None:
            self.add_log("진행 중인 변환이 끝나면 붙여 넣어 주세요.")
            return "break"
        focus = self.root.focus_get()
        if isinstance(focus, (tk.Entry, tk.Text)) and focus is not self.log:
            return None
        try:
            text = self.root.clipboard_get()
        except tk.TclError:
            self.report_error("클립보드에 글이 없습니다. AI가 보여 준 원고나 JSON을 복사한 뒤 다시 붙여 넣어 주세요.")
            return "break"
        candidate = Path(text.strip().strip('"')) if len(text) < 1000 and "\n" not in text.strip() else None
        try:
            if candidate is not None and candidate.is_file():
                self.on_drop((candidate,))
                return "break"
        except OSError:
            pass
        self.start_batch("apply", (None,), text=text)
        return "break"

    paste_json = paste_edit   # older name, kept for callers

    def choose_missing_images(self, pending):
        for name, note in pending.missing:
            description = f" · {note}" if note else ""
            self.set_status(f"편집에 필요한 그림 {name}이 없습니다. 이 자리에 넣을 그림을 골라 주세요.", "busy")
            self.add_log(f"필요한 그림 {name}{description}")
            selected = filedialog.askopenfilename(
                parent=self.root, title=f"'{name}' 자리에 넣을 그림 선택{description}"[:200],
                filetypes=[("그림", "*.png *.jpg *.jpeg")])
            if selected:
                pending.mapping[name] = Path(selected)
                self.add_log(f"{name} ← {Path(selected).name}", "ok")
            else:
                self.add_log(f"{name}을 고르지 않았습니다. 이 그림 편집은 건너뜁니다.", "error")

    # -- batch
    def start_batch(self, kind, paths, *, text=None, images=()):
        self.job = kind
        self.batch_paths = deque(paths)
        self.batch_total = len(paths)
        self.batch_index = 0
        self.batch_saved = 0
        self.batch_partial = 0
        self.batch_project = self.project
        self.batch_text = text
        self.batch_images = images
        self.hancom_results.clear()
        if kind == "export":
            self.markdown_results.clear()
        self.collect_project_markdown = not self.markdown_results
        self.output = None
        self.last_comparison = None
        self.last_page_note = None
        self.progress.configure(mode="determinate", maximum=self.batch_total, value=0)
        self.refresh()
        self.advance_batch()

    def advance_batch(self):
        self.progress.configure(value=self.batch_index)
        if not self.batch_paths:
            failed = self.batch_total - self.batch_saved
            summary = f"{self.batch_total}개 중 {self.batch_saved}개 저장"
            if failed:
                summary += f" · {failed}개 실패"
            if self.batch_partial:
                summary += f" · {self.batch_partial}개는 일부 편집 확인 필요"
            level = "error" if not self.batch_saved else "busy" if failed or self.batch_partial else "ok"
            self.job = None
            self.batch_text = None
            self.batch_images = ()
            self.refresh()
            self.set_status(summary, level)
            self.add_log(summary, level)
            if self.history_window is not None and self.history_window.winfo_exists():
                self.history_window.refresh_history(self.project)
            return

        path = self.batch_paths.popleft()
        self.batch_index += 1
        self.batch_label = f"{self.batch_index}/{self.batch_total} · {path.name if path else '붙여 넣은 원고·JSON'}"
        self.set_status(self.batch_label, "busy")
        self.add_log(f"처리 중 · {self.batch_label}", "busy")
        if self.job == "export":
            self.run_job(export_dropped, path, self.progress_notes.put)
        else:
            try:
                pending = self.prepare(path)
                self.choose_missing_images(pending)
            except Exception as error:
                detail = str(error) or type(error).__name__
                self.add_log(f"실패 · {self.batch_label} · {detail}", "error")
                self.root.after_idle(self.advance_batch)
                return
            self.run_job(finish_edit, pending)

    def prepare(self, path):
        options = {"text": self.batch_text, "images": self.batch_images, "active_project": self.batch_project}
        try:
            return prepare_edit(path, **options)
        except LargeDeletion as error:
            question = (f"{error}\n\n원고에 없는 문단·표를 원본에서도 지울까요?\n"
                        "‘아니요’를 누르면 이 원고는 적용하지 않습니다.")
            if not messagebox.askyesno("TR · 많이 지워지는 원고", question, icon="warning", parent=self.root):
                raise ValueError("원고에서 많이 빠진 부분이 있어 적용하지 않았습니다.") from None
            return prepare_edit(path, allow_large_delete=True, **options)

    def run_job(self, action, *args):
        def work():
            try:
                self.results.put((action(*args), None))
            except Exception as error:
                self.results.put((None, str(error) or type(error).__name__))

        threading.Thread(target=work, name="tr-converter").start()
        self.root.after(60, self.check_result)

    def check_result(self):
        note = None
        while True:
            try:
                note = self.progress_notes.get_nowait()
            except queue.Empty:
                break
        if note:
            self.set_status(f"{self.batch_label}\n{note}", "busy")
        try:
            result, error = self.results.get_nowait()
        except queue.Empty:
            self.root.after(60, self.check_result)
            return
        if error is not None:
            self.add_log(f"실패 · {self.batch_label} · {error}", "error")
        elif self.job == "export":
            project, detail = result
            self.select_project(project)
            self.add_markdown_results(project)
            if self.converted_pdf is not None:
                self.hancom_results[self.converted_pdf] = None
            self.add_log(f"{detail}  {project}", "ok")
        else:
            project, output, report, report_path = result
            self.select_project(project)
            if self.collect_project_markdown:
                self.add_markdown_results(project)
            self.output = output
            self.hancom_results[output] = None
            if report.failures or report.unresolved:
                self.batch_partial += 1
            self.add_log(f"{report}  {self.output}", "ok")
            for note in report.notes:
                self.add_log(f"AI 메모 · {note}")
            for warning in report.warnings:
                if warning.startswith("원고 비교"):
                    self.last_comparison = warning
                    self.add_log(warning, "ok")
                elif warning.startswith("쪽 수가"):
                    pages = re.findall(r"(\d+)쪽", warning)
                    self.last_page_note = (f"쪽 수 {pages[0]} → {pages[1]}쪽, 쪽 배치를 확인하세요"
                                           if len(pages) >= 2 else "쪽 수가 바뀌었습니다")
                    self.add_log(f"참고 · {warning}", "warn")
                else:
                    self.add_log(f"참고 · {warning}")
            for number, _, error_text in report.failures:
                self.add_log(f"{number}번째 편집 건너뜀 · {error_text}", "error")
            for label, instruction in report.unresolved:
                self.add_log(f"남은 지시 {label} · {instruction}", "error")
            if report_path is not None:
                self.add_log(f"적용 보고를 저장했습니다. AI에게 다시 보낼 메시지가 들어 있습니다.  {report_path}")
        if error is None:
            self.batch_saved += 1
        self.refresh()
        self.root.after_idle(self.advance_batch)

    # -- projects
    def add_markdown_results(self, project):
        manuscript = manuscript_document(project)
        if manuscript is not None:
            self.markdown_results[manuscript] = None
        self.markdown_results[project / AI_DOCUMENT] = None
        plain = text_document(project)
        if plain is not None:
            self.markdown_results[plain] = None

    def select_project(self, project):
        self.project = project
        meta = project_metadata(project) or {}
        source_name = meta.get("pdf_name") or meta.get("source_name")
        self.source_name = source_name if isinstance(source_name, str) and source_name else project.name
        self.converted_pdf = pdf_conversion(project)
        self.output = next(iter(project_outputs(project)), None) or self.converted_pdf

    def load_project(self, project):
        if self.job is not None:
            self.add_log("파일 처리가 끝나면 이전 프로젝트를 불러올 수 있습니다.")
            return False
        if not project_metadata(project):
            self.report_error(f"프로젝트를 찾을 수 없습니다. {project}")
            return False
        self.select_project(project)
        self.last_comparison = None
        self.last_page_note = None
        self.markdown_results.clear()
        self.add_markdown_results(project)
        self.hancom_results = dict.fromkeys(project_outputs(project))
        if self.converted_pdf is not None:
            self.hancom_results[self.converted_pdf] = None
        self.refresh()
        self.set_status("이전 프로젝트를 불러왔습니다.", "ok")
        self.add_log(str(project), "ok")
        return True

    def open_projects_folder(self):
        directory = projects_folder()
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            self.report_error(str(error))
            return
        self.open_file(directory)

    def open_history(self):
        if self.history_window is not None and self.history_window.winfo_exists():
            self.history_window.refresh_history(self.project)
            self.history_window.lift()
            self.history_window.focus_set()
            return
        self.history_window = show_project_history(
            self.root, fonts=self.fonts, colors=RESULT_COLORS, active_project=self.project,
            load_project=self.load_project, open_file=self.open_file,
        )
        restyle_history(self.history_window)

    # -- messages
    def set_status(self, text, level="idle"):
        colors = {"idle": MUTED, "busy": ACCENT_DARK, "ok": SUCCESS, "error": ERROR}
        self.status.configure(text=text, foreground=colors[level])

    def add_log(self, message, level="idle"):
        stamp = datetime.now().strftime("%H:%M:%S")
        self.log.configure(state="normal")
        self.log.insert("end", stamp + "   ", "time")
        self.log.insert("end", message + "\n", level)
        self.log.see("end")
        self.log.configure(state="disabled")

    def report_error(self, message):
        self.set_status("작업을 완료하지 못했습니다. 아래 기록을 확인하세요.", "error")
        self.add_log(message, "error")

    def callback_error(self, error_type, error, stack):
        traceback.print_exception(error_type, error, stack)
        self.report_error(str(error) or error_type.__name__)

    # -- files
    def open_file(self, path):
        if path is None:
            return
        try:
            if not path.exists():
                raise FileNotFoundError(f"파일 또는 폴더를 찾을 수 없습니다. {path}")
            try:
                os.startfile(path)
            except OSError as error:
                if path.suffix.lower() != ".md" or getattr(error, "winerror", None) != 1155:
                    raise
                os.startfile("notepad.exe", arguments=f'"{path}"')
        except OSError as error:
            self.report_error(str(error))

    def send_result(self, path):
        if self.send_file(path, allow_move=True) == "move":
            self.output = None
            self.hancom_results.pop(path, None)
            self.refresh()
            self.set_status("결과 파일을 프로젝트 밖으로 이동했습니다.", "ok")
            self.add_log(f"이동 후 프로젝트 폴더에서 빠진 파일 · {path.name}", "ok")

    def save_result(self):
        if self.output is None or self.job is not None:
            return
        name = self.output.name
        if self.output == self.converted_pdf:
            name = Path(self.source_name).with_suffix(".hwp").name
        self.save_copy_of(self.output, name=name)

    def ask_destination(self, title, name, kind):
        extension = Path(name).suffix.lower()
        downloads = Path.home() / "Downloads"
        path = filedialog.asksaveasfilename(parent=self.root, title=title, initialfile=name,
                                            defaultextension=extension,
                                            initialdir=str(downloads) if downloads.is_dir() else None,
                                            filetypes=[(kind, f"*{extension}")])
        return Path(path) if path else None

    def save_copy_of(self, source, *, name=None):
        markdown = source.suffix.lower() == ".md"
        if name is None:
            name = windows_filename(source.parent.name, f" - {source.name}") if markdown else source.name
        kind = "Markdown" if markdown else "한글 파일"
        target = self.ask_destination(f"{kind} 저장", name, kind)
        if target is None:
            return
        try:
            save_copy(source, target)
        except (OSError, ValueError) as error:
            self.report_error(str(error))
            return
        self.add_log(f"저장 · {target}", "ok")

    @staticmethod
    def bundle_title(paths):
        return {MANUSCRIPT: "TR 원고 묶음", AI_DOCUMENT: "TR AI용 md 묶음", TEXT_DOCUMENT: "TR 텍스트 묶음"}.get(
            paths[0].name, "TR 한글 파일 묶음")

    def save_bundle(self, paths):
        target = self.ask_destination("ZIP 묶음 저장", self.bundle_title(paths) + ".zip", "ZIP 묶음")
        if target is None:
            return
        try:
            write_bundle(paths, target)
        except (OSError, ValueError) as error:
            self.report_error(str(error))
            return
        self.add_log(f"ZIP {len(paths)}개 묶음 저장 · {target}", "ok")

    def drag_selected(self, paths):
        if len(paths) == 1:
            self.send_file(paths[0], allow_move=False)
        else:
            self.drag_bundle(paths)

    def drag_bundle(self, paths):
        # Keep the archive available for targets that read the file after the drop.
        folder = projects_folder() / "묶음"
        try:
            folder.mkdir(parents=True, exist_ok=True)
            target = next(candidate_paths(folder, self.bundle_title(paths), "", ".zip"))
            write_bundle(paths, target)
        except (OSError, ValueError) as error:
            self.report_error(str(error))
            return
        self.send_file(target, allow_move=False)

    def send_file(self, path, *, allow_move):
        try:
            effect = drag_file(path, allow_move=allow_move)
        except (OSError, RuntimeError, ValueError) as error:
            self.report_error(str(error))
            return None
        if effect == "copy":
            self.add_log(f"파일을 드래그하여 전달했습니다.  {path.name}", "ok")
        return effect

    def close(self):
        if self.job is not None:
            self.add_log("파일 처리가 끝나면 창을 닫을 수 있습니다.")
            return
        self.progress.stop()
        if self.receiver is not None:
            self.receiver.close()
        self.root.destroy()


# Kept beside the program, not in the repository (it holds other companies' logos). Windows caches
# icons by path, so a redesigned icon gets a new file name rather than overwriting this one.
ICON_FILE = "TR 아이콘.ico"


def use_tr_icon(root):
    """Show the TR icon on the window and taskbar."""
    icon = Path(__file__).with_name(ICON_FILE)
    if not icon.is_file():
        return
    try:
        root.iconbitmap(default=str(icon))   # default=: the history window uses it too
    except tk.TclError:
        pass


def main():
    try:
        # Group TR under its own taskbar button instead of Python's, so the TR icon shows.
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("TR.DocumentEditor")
    except (AttributeError, OSError):
        pass
    root = tk.Tk()
    use_tr_icon(root)
    ConverterWindow(root)
    root.mainloop()


if __name__ == "__main__":
    main()
