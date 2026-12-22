"""Windows 11 Fluent-inspired Light / Dark theme helpers for Tkinter / ttk (Tk 8.6 & 9.0)."""
from __future__ import annotations

import ctypes
import os
import tkinter as tk
from tkinter import ttk

UI_THEMES = ("light", "dark")

PALETTES = {
    "light": {
        "bg": "#f3f6fb",
        "surface": "#ffffff",
        "surface_alt": "#f8fafc",
        "header_bg": "#ffffff",
        "border": "#dbe3ef",
        "fg": "#0f172a",
        "fg_muted": "#64748b",
        "accent": "#2563eb",
        "accent_hover": "#1d4ed8",
        "success": "#059669",
        "success_hover": "#047857",
        "danger": "#dc2626",
        "danger_hover": "#b91c1c",
        "warning": "#d97706",
        "warning_hover": "#b45309",
        "indigo": "#4f46e5",
        "indigo_hover": "#4338ca",
        "sky": "#0284c7",
        "sky_hover": "#0369a1",
        "violet": "#7c3aed",
        "violet_hover": "#6d28d9",
        "btn_bg": "#e9eef6",
        "btn_hover": "#dce4f0",
        "btn_disabled_bg": "#e5e7eb",
        "btn_disabled_fg": "#94a3b8",
        "input_bg": "#ffffff",
        "select_bg": "#dbeafe",
        "select_fg": "#1e3a8a",
        "transcript_on": "#ffffff",
        "transcript_off": "#f1f5f9",
        "log_bg": "#0f172a",
        "log_fg": "#e2e8f0",
        "meter_bg": "#e2e8f0",
        "meter_border": "#cbd5e1",
        "ts_fg": "#64748b",
        "self_fg": "#1d4ed8",
        "self_bg": "#eff6ff",
        "other_fg": "#047857",
        "other_bg": "#ecfdf5",
        "partial_stable": "#0f172a",
        "partial_var": "#64748b",
        "refine_fg": "#2563eb",
        "search_bg": "#fef08a",
        "search_fg": "#0f172a",
        "badge_idle_bg": "#e2e8f0",
        "badge_idle_fg": "#475569",
        "badge_rec_bg": "#fee2e2",
        "badge_rec_fg": "#b91c1c",
        "badge_warn_bg": "#fef3c7",
        "badge_warn_fg": "#92400e",
    },
    "dark": {
        "bg": "#0f172a",
        "surface": "#1e293b",
        "surface_alt": "#162032",
        "header_bg": "#111c30",
        "border": "#334155",
        "fg": "#f1f5f9",
        "fg_muted": "#94a3b8",
        "accent": "#3b82f6",
        "accent_hover": "#60a5fa",
        "success": "#10b981",
        "success_hover": "#059669",
        "danger": "#ef4444",
        "danger_hover": "#dc2626",
        "warning": "#f59e0b",
        "warning_hover": "#d97706",
        "indigo": "#6366f1",
        "indigo_hover": "#4f46e5",
        "sky": "#0ea5e9",
        "sky_hover": "#0284c7",
        "violet": "#8b5cf6",
        "violet_hover": "#7c3aed",
        "btn_bg": "#273449",
        "btn_hover": "#334155",
        "btn_disabled_bg": "#1e293b",
        "btn_disabled_fg": "#64748b",
        "input_bg": "#0f172a",
        "select_bg": "#1d4ed8",
        "select_fg": "#ffffff",
        "transcript_on": "#131d2f",
        "transcript_off": "#0f172a",
        "log_bg": "#090f1d",
        "log_fg": "#cbd5e1",
        "meter_bg": "#1e293b",
        "meter_border": "#334155",
        "ts_fg": "#94a3b8",
        "self_fg": "#93c5fd",
        "self_bg": "#1e3a5f",
        "other_fg": "#6ee7b7",
        "other_bg": "#13392e",
        "partial_stable": "#f1f5f9",
        "partial_var": "#94a3b8",
        "refine_fg": "#60a5fa",
        "search_bg": "#a16207",
        "search_fg": "#fefce8",
        "badge_idle_bg": "#1e293b",
        "badge_idle_fg": "#94a3b8",
        "badge_rec_bg": "#450a0a",
        "badge_rec_fg": "#fca5a5",
        "badge_warn_bg": "#451a03",
        "badge_warn_fg": "#fde68a",
    },
}


def get_palette(theme: str) -> dict:
    return PALETTES["dark" if str(theme).lower() == "dark" else "light"]


def apply_windows_titlebar_theme(window: tk.Misc, dark: bool) -> None:
    """Enable/disable Windows 10/11 dark titlebar via DwmSetWindowAttribute."""
    if os.name != "nt":
        return
    try:
        window.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(window.winfo_id()) or window.winfo_id()
        val = ctypes.c_int(1 if dark else 0)
        for attr in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE (Win11 / older Win10)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(
                hwnd, attr, ctypes.byref(val), ctypes.sizeof(val)
            )
    except Exception:
        pass


def apply_ttk_theme(root: tk.Misc, theme: str = "light") -> dict:
    """Apply our Fluent-inspired Light or Dark ttk theme and return the palette."""
    p = get_palette(theme)
    style = ttk.Style(root)
    if "clam" in style.theme_names():
        style.theme_use("clam")

    font_base = ("BIZ UDゴシック", 9)
    font_bold = ("BIZ UDゴシック", 9, "bold")

    root.configure(background=p["bg"])
    root.option_add("*TCombobox*Listbox.background", p["surface"])
    root.option_add("*TCombobox*Listbox.foreground", p["fg"])
    root.option_add("*TCombobox*Listbox.selectBackground", p["select_bg"])
    root.option_add("*TCombobox*Listbox.selectForeground", p["select_fg"])

    style.configure(".", background=p["bg"], foreground=p["fg"],
                    font=font_base, bordercolor=p["border"], troughcolor=p["surface_alt"])
    style.configure("TFrame", background=p["bg"])
    style.configure("Card.TFrame", background=p["surface"])
    style.configure("Header.TFrame", background=p["header_bg"])
    style.configure("TLabel", background=p["bg"], foreground=p["fg"], font=font_base)
    style.configure("Muted.TLabel", background=p["bg"], foreground=p["fg_muted"],
                    font=("BIZ UDゴシック", 8))
    style.configure("Header.TLabel", background=p["header_bg"], foreground=p["fg"],
                    font=("BIZ UDゴシック", 11, "bold"))
    style.configure("Card.TLabel", background=p["surface"], foreground=p["fg"], font=font_base)
    style.configure("CardMuted.TLabel", background=p["surface"], foreground=p["fg_muted"],
                    font=("BIZ UDゴシック", 8))

    style.configure("TLabelframe", background=p["surface"], bordercolor=p["border"],
                    relief="solid", borderwidth=1)
    style.configure("TLabelframe.Label", background=p["surface"], foreground=p["fg"],
                    font=font_bold)

    style.configure("TNotebook", background=p["bg"], borderwidth=0, tabmargins=(2, 4, 2, 0))
    style.configure("TNotebook.Tab", background=p["btn_bg"], foreground=p["fg_muted"],
                    padding=(14, 7), font=font_bold, borderwidth=0)
    style.map("TNotebook.Tab",
              background=[("selected", p["surface"]), ("active", p["btn_hover"])],
              foreground=[("selected", p["accent"]), ("active", p["fg"])])

    style.configure("TButton", background=p["btn_bg"], foreground=p["fg"],
                    borderwidth=0, focusthickness=0, padding=(10, 5), font=font_base)
    style.map("TButton",
              background=[("disabled", p["btn_disabled_bg"]), ("active", p["btn_hover"])],
              foreground=[("disabled", p["btn_disabled_fg"]), ("active", p["fg"])])

    style.configure("Header.TButton", background=p["btn_bg"], foreground=p["fg"],
                    borderwidth=0, focusthickness=0, padding=(8, 4), font=("BIZ UDゴシック", 8, "bold"))
    style.map("Header.TButton",
              background=[("disabled", p["btn_disabled_bg"]), ("active", p["btn_hover"])],
              foreground=[("disabled", p["btn_disabled_fg"])])

    style.configure("TCheckbutton", background=p["bg"], foreground=p["fg"],
                    indicatorcolor=p["input_bg"], indicatorrelief="flat", padding=(2, 2))
    style.map("TCheckbutton",
              background=[("active", p["bg"])],
              indicatorcolor=[("selected", p["accent"]), ("active", p["btn_hover"])])

    style.configure("TEntry", fieldbackground=p["input_bg"], foreground=p["fg"],
                    insertcolor=p["fg"], bordercolor=p["border"], lightcolor=p["accent"],
                    darkcolor=p["border"], padding=(6, 4))
    style.configure("TCombobox", fieldbackground=p["input_bg"], foreground=p["fg"],
                    background=p["btn_bg"], arrowcolor=p["fg"], bordercolor=p["border"],
                    padding=(6, 4))
    style.map("TCombobox",
              fieldbackground=[("readonly", p["input_bg"]), ("disabled", p["surface_alt"])],
              foreground=[("readonly", p["fg"]), ("disabled", p["fg_muted"])],
              selectbackground=[("readonly", p["input_bg"])],
              selectforeground=[("readonly", p["fg"])])

    style.configure("TPanedwindow", background=p["bg"])
    style.configure("Sash", sashthickness=6, gripcount=0, background=p["bg"])

    style.configure("TScrollbar", background=p["btn_bg"], troughcolor=p["surface_alt"],
                    bordercolor=p["surface_alt"], arrowcolor=p["fg_muted"], relief="flat")
    style.map("TScrollbar", background=[("active", p["btn_hover"])])

    style.configure("Horizontal.TProgressbar", troughcolor=p["btn_bg"],
                    background=p["accent"], bordercolor=p["border"], thickness=8)

    style.configure("Treeview", background=p["surface"], fieldbackground=p["surface"],
                    foreground=p["fg"], bordercolor=p["border"], rowheight=24)
    style.configure("Treeview.Heading", background=p["surface_alt"], foreground=p["fg"],
                    font=font_bold, relief="flat")
    style.map("Treeview",
              background=[("selected", p["select_bg"])],
              foreground=[("selected", p["select_fg"])])

    apply_windows_titlebar_theme(root, dark=(theme == "dark"))
    return p


def style_flat_button(btn: tk.Button, bg: str, hover_bg: str, fg: str = "#ffffff",
                      disabled_bg: str = "#cbd5e1", disabled_fg: str = "#94a3b8") -> None:
    """Apply flat modern styling with hover feedback to a tk.Button."""
    btn._modern_colors = (bg, hover_bg, fg, disabled_bg, disabled_fg)
    is_disabled = str(btn.cget("state")) == "disabled"
    btn.configure(
        relief="flat",
        bd=0,
        highlightthickness=0,
        cursor="arrow" if is_disabled else "hand2",
        bg=disabled_bg if is_disabled else bg,
        fg=disabled_fg if is_disabled else fg,
        activebackground=hover_bg,
        activeforeground=fg,
        disabledforeground=disabled_fg,
    )
    if not getattr(btn, "_modern_hover_bound", False):
        def _enter(_e):
            if str(btn.cget("state")) != "disabled":
                c = getattr(btn, "_modern_colors", None)
                if c:
                    btn.configure(bg=c[1])

        def _leave(_e):
            c = getattr(btn, "_modern_colors", None)
            if c:
                is_dis = str(btn.cget("state")) == "disabled"
                btn.configure(bg=c[3] if is_dis else c[0],
                              cursor="arrow" if is_dis else "hand2")

        btn.bind("<Enter>", _enter, add="+")
        btn.bind("<Leave>", _leave, add="+")
        btn._modern_hover_bound = True
