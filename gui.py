"""
Beyond Signal Bot — desktop app (customer build, Windows).

A clean window instead of a console: the customer connects their Beyond Signal account, picks the pairs
to trade and clicks Start. No files to edit, no terminal, no code.

This is the PyInstaller entry point for customer builds (see customer/BUILD_WINDOWS.md). The server-side
bot still runs through main.py. Trading rules, lot limits and the signal feed all come from the Beyond
Signal server; the customer only chooses lot and pairs.

Layout: two columns — controls on the left, a live activity log on the right. Unlink lives on a Settings
page (gear in the header). CustomTkinter (modern, rounded widgets). Widgets are touched only on the main
thread. Background work (linking, connecting, the trading loop) runs in worker threads / the engine loop
and marshals UI updates back with root.after(0, ...). Every log line from the trading modules is captured
by a logging handler and shown in the activity panel.
"""
from __future__ import annotations

import asyncio
import logging
import os
import queue
import socket
import threading
import tkinter as tk
from tkinter import messagebox

import customtkinter as ctk
from PIL import Image

import pair_icons
import whats_new

from config import get_settings
from portal_link import (
    CLIENT_VERSION,
    PlanEnded,
    Unlinked,
    check_link,
    clear_device_key,
    fetch_config,
    fetch_plan_pairs,
    link_poll,
    link_start,
    load_device_key,
    unlink_remote,
    version_ok,
)
from settings_store import (
    DEFAULT_LOSS_LIMIT_USD,
    DEFAULT_PROFIT_TARGET_USD,
    LADDER_STEPS,
    clamp_lot,
    daily_limit_rules,
    default_ladder,
    ladder_rules,
    parse_ladder,
    load_settings,
    pairs_to_trade,
    parse_limit_usd,
    parse_pair_lots,
    save_settings,
)

SERVER_URL = os.environ.get("SIGNALTRADE_URL", "https://signal.beyond-signal.net").rstrip("/")
LINK_TIMEOUT_S = 600
LINK_CHECK_MS = 30_000   # how often the app asks the server "is this PC still linked?" (portal unlink shows up here)

# ── Refined light palette (colour goes on data/action, not chrome) ───────────────
GROUND = "#f4f6f6"       # window background
SURFACE = "#ffffff"      # cards
EDGE = "#e7eaec"         # card border
RULE = "#eef1f2"         # inner divider
INK = "#16221f"          # primary text
MUTED = "#5c6b70"        # secondary text
FAINT = "#6b797e"        # tertiary text

TEAL = "#0e857a"
TEAL_HOVER = "#0b6b62"
TEAL_INK = "#0b6b62"
TEAL_TINT = "#eaf5f2"
TEAL_EDGE = "#cfe6e0"

POS_BG = "#e4f4ea"       # connected pill
POS_INK = "#15603a"
WARN_BG = "#fdf4e2"      # not-connected pill / risk note
WARN_EDGE = "#f0dcae"
WARN_INK = "#8a5a12"
NEUTRAL_BG = "#eef1f2"   # version pill
NEUTRAL_INK = "#46555a"
NEG_EDGE = "#eecbc6"     # unlink button
NEG_INK = "#a93423"
GREEN = "#15834f"
STOP_RED = "#b91c1c"
STOP_RED_HOVER = "#991b1b"

TERM = "#0e1113"         # activity log panel
TERM_EDGE = "#0a0d0e"
TERM_INK = "#aeb9bc"
SASH_HOVER = "#cdd5d7"   # the draggable divider, while the mouse is on it

LOG_W_DEFAULT = 306      # activity log width (logical px); the customer drags the divider to change it
LOG_MIN_W = 220
LEFT_MIN_W = 520         # keeps the cards and the Start button usable however wide the log gets


class BotApp:
    def __init__(self, root: ctk.CTk) -> None:
        self.root = root
        self.log_q: queue.Queue[str] = queue.Queue()
        self.running = False
        self.linking = False
        self._link_checking = False
        self.device_key = load_device_key()
        self.allowed_pairs: list[str] = []
        self.pair_vars: dict[str, tk.BooleanVar] = {}
        self.pair_widgets: list = []            # pair tick boxes + lot boxes (locked while trading)
        self.pair_lot_entries: dict[str, ctk.CTkEntry] = {}
        self._saved_pair_lots: dict[str, str] = {}
        self._pair_imgs: list[ctk.CTkImage] = []
        self.entries: list[ctk.CTkEntry] = []

        # The trading engine (signal watcher + trade monitor) is asyncio-based and needs a LIVE
        # event loop. A Tk GUI has none, so we run one in a background thread for the engine.
        # Without it, start_watcher()/start_monitor() raise "no running event loop" and
        # "Start trading" hangs forever on "Starting…".
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self._run_loop, daemon=True).start()

        root.title("Beyond Signal Bot")
        root.geometry("940x628")
        root.minsize(880, 560)
        root.configure(fg_color=GROUND)

        self._build()
        self._attach_logging()
        self._load_saved()
        self._refresh_link_state()
        notes = whats_new.take_notes_to_show(CLIENT_VERSION, has_settings=bool(load_settings()))
        if notes:
            root.after(400, lambda: self._show_whats_new(notes))

        root.protocol("WM_DELETE_WINDOW", self._on_close)
        root.after(300, self._drain_log)
        root.after(1500, self._link_watch)

    # ── UI ───────────────────────────────────────────────────────────────────
    def _build(self) -> None:
        self._build_header()

        # One container holds either the main two-column view or the settings page.
        self.main_frame = ctk.CTkFrame(self.root, fg_color="transparent")
        self.main_frame.pack(side="top", fill="both", expand=True)
        self._build_main(self.main_frame)

        self.settings_frame = ctk.CTkFrame(self.root, fg_color="transparent")
        self._build_settings(self.settings_frame)

    def _build_header(self) -> None:
        head = ctk.CTkFrame(self.root, corner_radius=0, fg_color=SURFACE, height=68,
                            border_width=0)
        head.pack(side="top", fill="x")
        hin = ctk.CTkFrame(head, fg_color="transparent")
        hin.pack(fill="x", padx=18, pady=12)
        ctk.CTkLabel(hin, text="🤖", width=40, height=40, corner_radius=11, fg_color=TEAL,
                     text_color="white", font=ctk.CTkFont(size=19)).pack(side="left")
        tf = ctk.CTkFrame(hin, fg_color="transparent")
        tf.pack(side="left", padx=(12, 0))
        ctk.CTkLabel(tf, text="Beyond Signal Bot", text_color=INK,
                     font=ctk.CTkFont(size=16, weight="bold")).pack(anchor="w")
        ctk.CTkLabel(tf, text="Trading your signals, hands-off", text_color=MUTED,
                     font=ctk.CTkFont(size=11)).pack(anchor="w")

        # right side: settings gear · version pill · status pill
        self.gear_btn = ctk.CTkButton(hin, text="⚙", width=36, height=32, corner_radius=9,
                                      fg_color="transparent", hover_color=NEUTRAL_BG, text_color=MUTED,
                                      border_width=1, border_color=EDGE,
                                      font=ctk.CTkFont(size=16), command=self._show_settings)
        self.gear_btn.pack(side="right", padx=(10, 0))
        ctk.CTkLabel(hin, text=f"v{CLIENT_VERSION}", text_color=NEUTRAL_INK, fg_color=NEUTRAL_BG,
                     corner_radius=8, width=50, height=24,
                     font=ctk.CTkFont(size=11, weight="bold")).pack(side="right", padx=(10, 0))
        self.conn_pill = ctk.CTkLabel(hin, text="Not connected", text_color=WARN_INK, fg_color=WARN_BG,
                                      corner_radius=8, height=26, font=ctk.CTkFont(size=12, weight="bold"))
        self.conn_pill.pack(side="right", padx=(10, 0), ipadx=9)

    def _set_conn_pill(self, state: str) -> None:
        if state == "running":
            self.conn_pill.configure(text="● Trading", text_color=POS_INK, fg_color=POS_BG)
        elif state == "linked":
            self.conn_pill.configure(text="● Connected", text_color=POS_INK, fg_color=POS_BG)
        else:
            self.conn_pill.configure(text="Not connected", text_color=WARN_INK, fg_color=WARN_BG)

    def _build_main(self, parent) -> None:
        # Two panes with a draggable divider: the customer makes the activity log wider or slimmer.
        # (tk.PanedWindow sizes in real pixels; CustomTkinter widgets are DPI-scaled, so scale the limits too.)
        try:
            scale = ctk.ScalingTracker.get_window_scaling(self.root)
        except Exception:
            scale = 1.0
        self._log_w_default = int(LOG_W_DEFAULT * scale)
        self.pane = tk.PanedWindow(parent, orient="horizontal", bd=0, sashwidth=int(8 * scale),
                                   sashrelief="flat", sashcursor="sb_h_double_arrow",
                                   opaqueresize=True, bg=GROUND)
        self.pane.pack(fill="both", expand=True)
        # The divider is the only bare part of the pane: tint it on hover so it reads as draggable;
        # double-click puts the log back to its default width.
        self.pane.bind("<Motion>", lambda _e: self.pane.configure(bg=SASH_HOVER))
        self.pane.bind("<Leave>", lambda _e: self.pane.configure(bg=GROUND))
        self.pane.bind("<Double-Button-1>", lambda _e: self._reset_log_width())

        # LEFT: scrollable cards + pinned Start button
        left_pane = ctk.CTkFrame(self.pane, fg_color=GROUND, corner_radius=0)
        left_pane.columnconfigure(0, weight=1)
        left_pane.rowconfigure(0, weight=1)
        self.pane.add(left_pane, minsize=int(LEFT_MIN_W * scale), stretch="always")
        left = ctk.CTkFrame(left_pane, fg_color="transparent")
        left.grid(row=0, column=0, sticky="nsew", padx=(14, 3), pady=12)
        left.columnconfigure(0, weight=1)
        left.rowconfigure(0, weight=1)

        cards = ctk.CTkScrollableFrame(left, fg_color="transparent")
        cards.grid(row=0, column=0, sticky="nsew")
        cards.columnconfigure(0, weight=1)

        # Connect / account card
        b1 = self._card(cards, "Beyond Signal account")
        self.link_status = ctk.CTkLabel(b1, text="", wraplength=440, justify="left", anchor="w",
                                        text_color=MUTED, font=ctk.CTkFont(size=13))
        self.link_status.pack(fill="x")
        self.code_row = ctk.CTkFrame(b1, fg_color=TEAL_TINT, corner_radius=12,
                                     border_width=1, border_color=TEAL_EDGE)
        self.code_label = ctk.CTkLabel(self.code_row, text="", text_color=TEAL_INK,
                                       font=ctk.CTkFont(family="Consolas", size=24, weight="bold"))
        self.code_label.pack(side="left", padx=(16, 10), pady=10)
        self.copy_btn = ctk.CTkButton(self.code_row, text="Copy", width=66, height=32, corner_radius=8,
                                      fg_color=SURFACE, hover_color=TEAL_TINT, text_color=TEAL_INK,
                                      border_width=1, border_color=TEAL_EDGE,
                                      font=ctk.CTkFont(size=12, weight="bold"), command=self._copy_code)
        self.copy_btn.pack(side="left", padx=(0, 12), pady=10)
        self.link_btn = ctk.CTkButton(b1, text="Connect account", command=self._on_connect,
                                      height=38, corner_radius=10, fg_color=TEAL, hover_color=TEAL_HOVER,
                                      text_color="white", font=ctk.CTkFont(size=13, weight="bold"))
        self.link_btn.pack(anchor="w", pady=(12, 0))

        # Trade settings card
        b2 = self._card(cards, "Trade settings")
        self.var_lot = tk.StringVar(value="0.01")
        ctk.CTkLabel(b2, text="The bot trades the account you're signed into in MetaTrader 5. "
                             "Open MT5 and log in — no account number or password needed here.",
                     wraplength=440, justify="left", anchor="w", text_color=MUTED,
                     font=ctk.CTkFont(size=12)).pack(fill="x", pady=(0, 4))
        self._field(b2, "Default lot size per trade (0.01–1.00)", self.var_lot, full=False)
        ctk.CTkLabel(b2, text="Used for every pair without its own lot. Set a pair's lot under \"Pairs to trade\".",
                     wraplength=440, justify="left", anchor="w", text_color=FAINT,
                     font=ctk.CTkFont(size=11)).pack(fill="x", pady=(4, 0))
        note = ctk.CTkFrame(b2, fg_color=WARN_BG, corner_radius=9, border_width=1, border_color=WARN_EDGE)
        note.pack(fill="x", pady=(10, 0))
        ctk.CTkLabel(note, text="⚠  Keep risk small. With about $1,000 equity, stay at or below 0.05 lots "
                               "— larger sizes can lose fast.",
                     wraplength=430, justify="left", anchor="w", text_color=WARN_INK,
                     font=ctk.CTkFont(size=11, weight="bold")).pack(fill="x", padx=11, pady=8)

        # Daily limits card: the customer's own profit target / loss limit, or none (untick)
        b4 = self._card(cards, "Daily limits")
        ctk.CTkLabel(b4, text="When a limit is reached the bot opens no new trades until the next day "
                             f"(resets at {get_settings().local_time_start}, your PC's time). Trades already open "
                             "keep being managed. Untick a limit to trade with no limit.",
                     wraplength=440, justify="left", anchor="w", text_color=MUTED,
                     font=ctk.CTkFont(size=12)).pack(fill="x", pady=(0, 6))
        self.var_profit_on = tk.BooleanVar(value=True)
        self.var_profit_usd = tk.StringVar(value=f"{DEFAULT_PROFIT_TARGET_USD:g}")
        self.var_loss_on = tk.BooleanVar(value=True)
        self.var_loss_usd = tk.StringVar(value=f"{DEFAULT_LOSS_LIMIT_USD:g}")
        self.limit_checks: list[ctk.CTkCheckBox] = []
        self.limit_entries: dict[str, tuple] = {}   # key -> (tick var, amount entry, hint label, hint text)
        self._limit_row(b4, "profit", "Daily profit target", self.var_profit_on, self.var_profit_usd,
                        "Stop for the day once today's closed profit reaches this.")
        self._limit_row(b4, "loss", "Daily loss limit", self.var_loss_on, self.var_loss_usd,
                        "Stop for the day once the account is down this much from today's start or "
                        "today's high (open trades included).")

        # Pairs card
        b3 = self._card(cards, "Pairs to trade")
        ptop = ctk.CTkFrame(b3, fg_color="transparent")
        ptop.pack(fill="x")
        self.pairs_hint = ctk.CTkLabel(ptop, text="Connect your account to see the pairs your plan allows.",
                                       wraplength=300, justify="left", anchor="w", text_color=MUTED,
                                       font=ctk.CTkFont(size=12))
        self.pairs_hint.pack(side="left", fill="x", expand=True)
        self.sel_all_btn = ctk.CTkButton(ptop, text="Select all", width=80, height=30, corner_radius=9,
                                         fg_color=TEAL, hover_color=TEAL_HOVER, text_color="white",
                                         font=ctk.CTkFont(size=12, weight="bold"), command=self._select_all)
        self.clr_all_btn = ctk.CTkButton(ptop, text="Clear all", width=78, height=30, corner_radius=9,
                                         fg_color="transparent", hover_color=TEAL_TINT, text_color=TEAL_INK,
                                         border_width=1, border_color=TEAL, font=ctk.CTkFont(size=12, weight="bold"),
                                         command=self._clear_all)
        self.pairs_grid = ctk.CTkFrame(b3, fg_color="transparent")
        self.pairs_grid.pack(fill="x", pady=(10, 0))

        # Pinned Start/Stop + status
        startwrap = ctk.CTkFrame(left, fg_color="transparent")
        startwrap.grid(row=1, column=0, sticky="ew", pady=(12, 0))
        self.start_btn = ctk.CTkButton(startwrap, text="▶  Start trading", command=self._on_start,
                                       height=48, corner_radius=13, fg_color=TEAL, hover_color=TEAL_HOVER,
                                       text_color="white", font=ctk.CTkFont(size=15, weight="bold"))
        self.start_btn.pack(fill="x")
        srow = ctk.CTkFrame(startwrap, fg_color="transparent")
        srow.pack(fill="x", pady=(7, 0))
        self.status_label = ctk.CTkLabel(srow, text="Stopped", text_color=MUTED,
                                         font=ctk.CTkFont(size=12, weight="bold"), anchor="w")
        self.status_label.pack(side="left")
        # Test: check signals arrive + open and immediately close one trade with dummy SL/TP
        self.test_btn = ctk.CTkButton(srow, text="Run test trade", width=118, height=28, corner_radius=9,
                                      fg_color="transparent", hover_color=TEAL_TINT, text_color=TEAL_INK,
                                      border_width=1, border_color=TEAL, font=ctk.CTkFont(size=12, weight="bold"),
                                      command=self._on_test)
        self.test_btn.pack(side="right")
        self.testing = False

        # RIGHT: activity log (full height, resizable via the divider)
        right_pane = ctk.CTkFrame(self.pane, fg_color=GROUND, corner_radius=0)
        right_pane.columnconfigure(0, weight=1)
        right_pane.rowconfigure(0, weight=1)
        self.pane.add(right_pane, minsize=int(LOG_MIN_W * scale), width=self._log_w_default, stretch="never")
        right = ctk.CTkFrame(right_pane, fg_color=TERM, corner_radius=14, border_width=1, border_color=TERM_EDGE)
        right.grid(row=0, column=0, sticky="nsew", padx=(3, 14), pady=12)
        right.columnconfigure(0, weight=1)
        right.rowconfigure(1, weight=1)
        lh = ctk.CTkFrame(right, fg_color="transparent")
        lh.grid(row=0, column=0, sticky="ew", padx=14, pady=(10, 6))
        ctk.CTkLabel(lh, text="❯  Activity log", text_color="#d6e0e2",
                     font=ctk.CTkFont(size=12, weight="bold")).pack(side="left")
        # Clear: only while the bot is stopped (a running bot's log is the record of what it is doing)
        self.clear_log_btn = ctk.CTkButton(lh, text="Clear", width=54, height=24, corner_radius=7,
                                           fg_color="transparent", hover_color="#1c2326",
                                           text_color="#c3cdd0", text_color_disabled="#3d484c",
                                           border_width=1, border_color="#2b3438",
                                           font=ctk.CTkFont(size=11, weight="bold"), command=self._clear_log)
        self.clear_log_btn.pack(side="right")
        self.live_label = ctk.CTkLabel(lh, text="", text_color="#5c6c70", font=ctk.CTkFont(size=10))
        self.live_label.pack(side="right", padx=(0, 10))
        self.log = ctk.CTkTextbox(right, corner_radius=0, fg_color=TERM, text_color=TERM_INK,
                                  border_width=0, font=ctk.CTkFont(family="Consolas", size=11), wrap="word")
        self.log.grid(row=1, column=0, sticky="nsew", padx=10, pady=(0, 10))
        self.log.configure(state="disabled")

    def _limit_row(self, parent, key: str, title: str, on_var: tk.BooleanVar, usd_var: tk.StringVar,
                   hint: str) -> None:
        row = ctk.CTkFrame(parent, fg_color="transparent")
        row.pack(fill="x", pady=(8, 0))
        cb = ctk.CTkCheckBox(row, text=title, variable=on_var, onvalue=True, offvalue=False,
                             checkbox_width=18, checkbox_height=18, corner_radius=5, fg_color=TEAL,
                             hover_color=TEAL_HOVER, text_color=INK, font=ctk.CTkFont(size=13, weight="bold"),
                             command=self._sync_limit_entries)
        cb.pack(side="left")
        entry = ctk.CTkEntry(row, textvariable=usd_var, width=110, height=34, corner_radius=9)
        entry.pack(side="right")
        ctk.CTkLabel(row, text="USD  $", text_color=MUTED, font=ctk.CTkFont(size=12)).pack(side="right", padx=(0, 6))
        label = ctk.CTkLabel(parent, text=hint, wraplength=440, justify="left", anchor="w",
                             text_color=FAINT, font=ctk.CTkFont(size=11))
        label.pack(fill="x", padx=(26, 0))
        self.limit_checks.append(cb)
        self.limit_entries[key] = (on_var, entry, label, hint)

    def _sync_limit_entries(self) -> None:
        """An unticked limit's amount is greyed out (and says so); inputs stay locked while trading."""
        for on_var, entry, label, hint in self.limit_entries.values():
            on = bool(on_var.get())
            entry.configure(state="normal" if on and not self.running else "disabled",
                            text_color=INK if on else FAINT)
            label.configure(text=hint if on else "Off — no limit, the bot keeps trading all day.",
                            text_color=FAINT if on else WARN_INK)

    def _reset_log_width(self) -> None:
        total = self.pane.winfo_width()
        if total > self._log_w_default:
            self.pane.sash_place(0, total - self._log_w_default, 0)

    def _clear_log(self) -> None:
        if self.running:
            return
        try:   # drop lines still waiting to be shown too
            while True:
                self.log_q.get_nowait()
        except queue.Empty:
            pass
        self.log.configure(state="normal")
        self.log.delete("1.0", "end")
        self.log.configure(state="disabled")

    def _set_log_running(self, on: bool) -> None:
        self.clear_log_btn.configure(state="disabled" if on else "normal")
        self.live_label.configure(text="● live" if on else "", text_color="#3fb27f")

    def _build_settings(self, parent) -> None:
        # header
        top = ctk.CTkFrame(parent, fg_color="transparent")
        top.pack(fill="x", padx=18, pady=(14, 6))
        ctk.CTkButton(top, text="←  Back", width=78, height=32, corner_radius=9, fg_color="transparent",
                      hover_color=NEUTRAL_BG, text_color=MUTED, border_width=1, border_color=EDGE,
                      font=ctk.CTkFont(size=13, weight="bold"), command=self._show_main).pack(side="left")
        ctk.CTkLabel(top, text="Settings", font=ctk.CTkFont(size=18, weight="bold"),
                     text_color=INK).pack(side="left", padx=(12, 0))

        wrap = ctk.CTkScrollableFrame(parent, fg_color="transparent")
        wrap.pack(fill="both", expand=True, padx=14, pady=(6, 14))
        wrap.columnconfigure(0, weight=1)

        # Account
        acc = self._card(wrap, "Account")
        self.settings_account = ctk.CTkLabel(acc, text="", wraplength=600, justify="left", anchor="w",
                                             text_color=MUTED, font=ctk.CTkFont(size=13))
        self.settings_account.pack(fill="x")
        row = ctk.CTkFrame(acc, fg_color="transparent")
        row.pack(fill="x", pady=(12, 0))
        txt = ctk.CTkFrame(row, fg_color="transparent")
        txt.pack(side="left", fill="x", expand=True)
        ctk.CTkLabel(txt, text="Unlink this computer", anchor="w", text_color=INK,
                     font=ctk.CTkFont(size=13, weight="bold")).pack(anchor="w")
        ctk.CTkLabel(txt, text="Stops the bot here. You can link again any time with a new code.",
                     anchor="w", text_color=FAINT, wraplength=520, justify="left",
                     font=ctk.CTkFont(size=11)).pack(anchor="w")
        self.unlink_btn = ctk.CTkButton(row, text="Unlink", width=96, height=36, corner_radius=9,
                                        fg_color="transparent", hover_color="#fbeae7", text_color=NEG_INK,
                                        border_width=1, border_color=NEG_EDGE,
                                        font=ctk.CTkFont(size=12, weight="bold"), command=self._on_unlink)
        self.unlink_btn.pack(side="right")

        self._build_ladder_card(wrap)

        # About
        ab = self._card(wrap, "About")
        ctk.CTkLabel(ab, text=f"Beyond Signal Bot · v{CLIENT_VERSION}", anchor="w", text_color=INK,
                     font=ctk.CTkFont(size=13, weight="bold")).pack(anchor="w")
        ctk.CTkLabel(ab, text="You're on the latest version.", anchor="w", text_color=FAINT,
                     font=ctk.CTkFont(size=11)).pack(anchor="w", pady=(2, 0))

    def _build_ladder_card(self, wrap) -> None:
        """Adaptive SL & TP: on/off, early protection on/off, and how much profit each step locks."""
        card = self._card(wrap, "Adaptive stop loss & take profit")
        self.var_adaptive_on = tk.BooleanVar(value=True)
        self.var_early_on = tk.BooleanVar(value=True)
        self.ladder_vars: dict[str, tk.StringVar] = {k: tk.StringVar(value=v) for k, v in default_ladder().items()}
        self.ladder_entries: dict[str, ctk.CTkEntry] = {}
        self.ladder_rows: list = []   # ([(label, normal colour)], is_early_step): greyed when switched off

        def switch(parent, text, var, sub):
            row = ctk.CTkFrame(parent, fg_color="transparent")
            row.pack(fill="x", pady=(0, 8))
            sw = ctk.CTkSwitch(row, text=text, variable=var, onvalue=True, offvalue=False,
                               progress_color=TEAL, button_hover_color=TEAL_HOVER, text_color=INK,
                               font=ctk.CTkFont(size=13, weight="bold"), command=self._sync_ladder)
            sw.pack(anchor="w")
            ctk.CTkLabel(row, text=sub, wraplength=560, justify="left", anchor="w", text_color=FAINT,
                         font=ctk.CTkFont(size=11)).pack(fill="x", padx=(48, 0))
            return sw

        self.adaptive_switch = switch(
            card, "Adaptive SL & TP", self.var_adaptive_on,
            "Moves the stop loss into profit as price heads to the signal's TP1, then moves the take profit on to "
            "TP2 and trails it. Gold is held instead: it keeps its stop loss, has no take profit and closes at 20:40 UTC "
            "(4:40 am Malaysia). Off: every trade keeps the signal's stop loss and take profit (TP1) unchanged.")
        self.early_switch = switch(
            card, "Early protection", self.var_early_on,
            "The small steps before 60%: cut the risk in half at 20%, then lock a little profit at 25-50%.")

        ctk.CTkLabel(card, text="Lock = how far the stop loss moves toward TP1, in % of the entry-to-TP1 distance "
                                "(50% = halfway). Leave a box empty for the recommended value.",
                     wraplength=560, justify="left", anchor="w", text_color=MUTED,
                     font=ctk.CTkFont(size=11)).pack(fill="x", pady=(4, 6))

        table = ctk.CTkFrame(card, fg_color=NEUTRAL_BG, corner_radius=10)
        table.pack(fill="x")
        table.columnconfigure(0, weight=1)
        ctk.CTkLabel(table, text="When price reaches", text_color=MUTED, anchor="w",
                     font=ctk.CTkFont(size=11, weight="bold")).grid(row=0, column=0, sticky="w", padx=12, pady=(8, 2))
        ctk.CTkLabel(table, text="Stop loss locks", text_color=MUTED, anchor="e",
                     font=ctk.CTkFont(size=11, weight="bold")).grid(row=0, column=1, columnspan=2, sticky="e",
                                                                    padx=12, pady=(8, 2))

        def row(r, label, key=None, note="", early=False):
            lab = ctk.CTkLabel(table, text=label, text_color=INK, anchor="w", font=ctk.CTkFont(size=12))
            lab.grid(row=r, column=0, sticky="w", padx=12, pady=3)
            widgets = [(lab, INK)]
            if key is None:
                n = ctk.CTkLabel(table, text=note, text_color=MUTED, anchor="e", font=ctk.CTkFont(size=12))
                n.grid(row=r, column=1, columnspan=2, sticky="e", padx=12, pady=3)
                widgets.append((n, MUTED))
            else:
                e = ctk.CTkEntry(table, textvariable=self.ladder_vars[key], width=56, height=28, corner_radius=7,
                                 justify="center", font=ctk.CTkFont(size=12))
                e.grid(row=r, column=1, sticky="e", pady=3)
                pct = ctk.CTkLabel(table, text=f"%{note}", text_color=MUTED, anchor="w", font=ctk.CTkFont(size=12))
                pct.grid(row=r, column=2, sticky="w", padx=(4, 12), pady=3)
                self.ladder_entries[key] = e
                widgets.append((pct, MUTED))
            self.ladder_rows.append((widgets, early))

        row(1, "20% of the way to TP1", note="risk cut in half", early=True)
        r = 2
        for key, _, trigger, _ in LADDER_STEPS:
            if key == "phase2":
                row(r, "Near TP1 (90%) — TP moves on to TP2", key)
            elif key == "phase1":
                row(r, "60% of the way to TP1", key, note="  then follows price")
            else:
                row(r, f"{trigger}% of the way to TP1", key, early=True)
            r += 1
        row(r, "After TP1 — stop loss trails behind price by", "trailing", note=" of entry→TP2")
        ctk.CTkFrame(table, fg_color="transparent", height=6).grid(row=r + 1, column=0)

        brow = ctk.CTkFrame(card, fg_color="transparent")
        brow.pack(fill="x", pady=(10, 0))
        self.ladder_note = ctk.CTkLabel(brow, text="", wraplength=420, justify="left", anchor="w",
                                        text_color=WARN_INK, font=ctk.CTkFont(size=11, weight="bold"))
        self.ladder_note.pack(side="left", fill="x", expand=True)
        self.ladder_reset_btn = ctk.CTkButton(brow, text="Reset to recommended", width=160, height=30,
                                              corner_radius=9, fg_color="transparent", hover_color=TEAL_TINT,
                                              text_color=TEAL_INK, border_width=1, border_color=TEAL,
                                              font=ctk.CTkFont(size=12, weight="bold"), command=self._reset_ladder)
        self.ladder_reset_btn.pack(side="right")

    def _reset_ladder(self) -> None:
        if self.running:
            return
        self.var_adaptive_on.set(True)
        self.var_early_on.set(True)
        for k, v in default_ladder().items():
            self.ladder_vars[k].set(v)
        self._sync_ladder()

    def _sync_ladder(self) -> None:
        """Grey out what's switched off; lock everything while trading (changes apply on the next Start)."""
        adaptive = bool(self.var_adaptive_on.get())
        early = bool(self.var_early_on.get())
        editable = not self.running
        for sw in (self.adaptive_switch, self.ladder_reset_btn):
            sw.configure(state="normal" if editable else "disabled")
        self.early_switch.configure(state="normal" if editable and adaptive else "disabled")
        early_keys = {k for k, *_ in LADDER_STEPS if k.startswith("early_step")}
        for key, e in self.ladder_entries.items():
            on = adaptive and (early or key not in early_keys)
            e.configure(state="normal" if on and editable else "disabled", text_color=INK if on else FAINT)
        for widgets, is_early in self.ladder_rows:
            on = adaptive and (early or not is_early)
            for w, color in widgets:
                w.configure(text_color=color if on else FAINT)
        if self.running:
            self.ladder_note.configure(text="Stop trading to change these.", text_color=MUTED)
        elif not adaptive:
            self.ladder_note.configure(text="Off — trades keep the signal's stop loss and TP1.", text_color=WARN_INK)
        else:
            self.ladder_note.configure(text="")

    def _show_settings(self) -> None:
        self._refresh_settings_account()
        self.main_frame.pack_forget()
        self.settings_frame.pack(side="top", fill="both", expand=True)

    def _show_main(self) -> None:
        self.settings_frame.pack_forget()
        self.main_frame.pack(side="top", fill="both", expand=True)

    def _refresh_settings_account(self) -> None:
        if self.device_key:
            self.settings_account.configure(text="✓ Linked to your Beyond Signal account.", text_color=GREEN)
            self.unlink_btn.configure(state="normal")
        else:
            self.settings_account.configure(text="Not linked yet. Connect your account from the main screen.",
                                            text_color=MUTED)
            self.unlink_btn.configure(state="disabled")

    def _card(self, parent, title: str) -> ctk.CTkFrame:
        card = ctk.CTkFrame(parent, corner_radius=14, fg_color=SURFACE, border_width=1, border_color=EDGE)
        card.pack(fill="x", pady=(0, 14))
        ctk.CTkLabel(card, text=title, text_color=INK,
                     font=ctk.CTkFont(size=14, weight="bold")).pack(anchor="w", padx=16, pady=(14, 2))
        inner = ctk.CTkFrame(card, fg_color="transparent")
        inner.pack(fill="x", padx=16, pady=(4, 16))
        return inner

    def _field(self, parent, label, var, show=None, full=True) -> None:
        ctk.CTkLabel(parent, text=label, text_color=MUTED, anchor="w",
                     font=ctk.CTkFont(size=12)).pack(fill="x", pady=(8, 2))
        e = ctk.CTkEntry(parent, textvariable=var, show=show, height=38, corner_radius=10)
        if full:
            e.pack(fill="x")
        else:
            e.configure(width=150)
            e.pack(anchor="w")
        self.entries.append(e)

    def _copy_code(self) -> None:
        code = self.code_label.cget("text")
        if not code:
            return
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(code)
            self.copy_btn.configure(text="Copied")
            self.root.after(1200, lambda: self.copy_btn.configure(text="Copy"))
        except Exception:
            pass

    # ── logging into the panel ─────────────────────────────────────────────────
    def _attach_logging(self) -> None:
        q = self.log_q

        class QueueHandler(logging.Handler):
            def emit(self, record):
                try:
                    q.put_nowait(self.format(record))
                except Exception:
                    pass

        h = QueueHandler()
        h.setFormatter(logging.Formatter("%(asctime)s  %(message)s", datefmt="%H:%M:%S"))
        root_logger = logging.getLogger()
        root_logger.setLevel(logging.INFO)
        root_logger.addHandler(h)
        logging.getLogger("httpx").setLevel(logging.WARNING)

    def _log(self, line: str) -> None:
        self.log_q.put_nowait(line)

    def _drain_log(self) -> None:
        lines = []
        try:
            while True:
                lines.append(self.log_q.get_nowait())
        except queue.Empty:
            pass
        if lines:
            self.log.configure(state="normal")
            for ln in lines:
                self.log.insert("end", ln + "\n")
            self.log.see("end")
            self.log.configure(state="disabled")
        if self.running:
            import signal_watcher
            if signal_watcher.portal_unlinked:
                self._lost_link()   # the trading engine was refused: unlinked from the portal
            else:
                self._refresh_running_status()
        self.root.after(300, self._drain_log)

    def _refresh_running_status(self) -> None:
        """While running, say honestly whether signals are arriving (not just "Running" during a server outage)."""
        import signal_watcher
        import mt5_service
        down = signal_watcher.feed_down_minutes()
        s = get_settings()
        if signal_watcher.portal_block_new:
            text, color = "● Plan ended — managing open trades, no new ones", WARN_INK
        elif s.daily_drawdown_enabled and mt5_service._daily_loss_limit_hit:
            text, color = f"● Daily loss limit reached — no new trades until {s.local_time_start}", WARN_INK
        elif s.daily_profit_target_enabled and mt5_service._daily_profit_target_hit:
            text, color = f"● Daily profit target reached — no new trades until {s.local_time_start}", GREEN
        elif down is not None and down >= 1:
            text, color = f"● Running — waiting for signals (server not responding for {down:.0f} min)", WARN_INK
        else:
            text, color = "● Running — trading the signals", GREEN
        if self.status_label.cget("text") != text:
            self.status_label.configure(text=text, text_color=color)

    # ── saved settings ─────────────────────────────────────────────────────────
    def _load_saved(self) -> None:
        s = load_settings()
        if s.get("lot_size"):
            self.var_lot.set(str(s["lot_size"]))
        self._saved_pairs = list(s.get("pairs") or [])
        saved_lots = s.get("pair_lots")
        self._saved_pair_lots = {str(k): str(v) for k, v in saved_lots.items()} if isinstance(saved_lots, dict) else {}
        # Daily limits (a settings file from before v1.1.6 has none: both on, at the defaults)
        if s.get("profit_target_on") is not None:
            self.var_profit_on.set(bool(s["profit_target_on"]))
        if s.get("profit_target_usd"):
            self.var_profit_usd.set(str(s["profit_target_usd"]))
        if s.get("loss_limit_on") is not None:
            self.var_loss_on.set(bool(s["loss_limit_on"]))
        if s.get("loss_limit_usd"):
            self.var_loss_usd.set(str(s["loss_limit_usd"]))
        self._sync_limit_entries()
        # Adaptive SL & TP (before v1.1.8 none saved: on, recommended values)
        if s.get("adaptive_on") is not None:
            self.var_adaptive_on.set(bool(s["adaptive_on"]))
        if s.get("early_on") is not None:
            self.var_early_on.set(bool(s["early_on"]))
        if isinstance(s.get("ladder"), dict):
            for k, v in s["ladder"].items():
                if k in self.ladder_vars and v is not None:
                    self.ladder_vars[k].set(str(v))
        self._sync_ladder()

    def _collect(self) -> dict:
        # Per-pair lots: what's in the boxes now; pairs not shown (plan not loaded yet) keep their saved lot
        pair_lots = dict(getattr(self, "_saved_pair_lots", {}))
        for p, entry in self.pair_lot_entries.items():
            text = entry.get().strip()
            if text:
                pair_lots[p] = text
            else:
                pair_lots.pop(p, None)
        return {
            "lot_size": clamp_lot(self.var_lot.get()),
            "pairs": [p for p, v in self.pair_vars.items() if v.get()],
            "pair_lots": pair_lots,
            "profit_target_on": bool(self.var_profit_on.get()),
            "profit_target_usd": self.var_profit_usd.get().strip(),
            "loss_limit_on": bool(self.var_loss_on.get()),
            "loss_limit_usd": self.var_loss_usd.get().strip(),
            "adaptive_on": bool(self.var_adaptive_on.get()),
            "early_on": bool(self.var_early_on.get()),
            "ladder": {k: v.get().strip() for k, v in self.ladder_vars.items()},
        }

    def _limits_error(self, data: dict) -> str | None:
        """Why the pair lots or daily limits can't be used as typed, or None when they're fine."""
        _, lot_err = parse_pair_lots(data.get("pair_lots"))
        if lot_err:
            return lot_err
        if data.get("adaptive_on"):
            _, ladder_err = parse_ladder(data.get("ladder"), bool(data.get("early_on")))
            if ladder_err:
                return "Adaptive SL & TP (Settings ⚙): " + ladder_err
        if data["profit_target_on"] and parse_limit_usd(data["profit_target_usd"]) is None:
            return "Enter a daily profit target in dollars (for example 50), or untick it for no target."
        if data["loss_limit_on"] and parse_limit_usd(data["loss_limit_usd"]) is None:
            return "Enter a daily loss limit in dollars (for example 100), or untick it for no limit."
        return None

    # ── link state ─────────────────────────────────────────────────────────────
    def _refresh_link_state(self) -> None:
        if self.device_key:
            self.link_status.configure(text="✓ Linked to your Beyond Signal account. "
                                            "Manage or unlink in Settings (⚙).", text_color=GREEN)
            self.code_row.pack_forget()
            self.link_btn.pack_forget()
            self._set_conn_pill("linked")
            self._load_pairs_async()
        else:
            self.link_status.configure(
                text="Connect this bot to your account. You'll get a code to enter at "
                     f"{SERVER_URL}/bot while signed in (Premium).", text_color=MUTED)
            self.link_btn.configure(text="Connect account", command=self._on_connect, state="normal",
                                    fg_color=TEAL, text_color="white", border_width=0, hover_color=TEAL_HOVER)
            self.link_btn.pack(anchor="w", pady=(12, 0))
            self._set_conn_pill("off")
        self._update_start_enabled()

    def _update_start_enabled(self) -> None:
        ok = bool(self.device_key) and not self.running
        self.start_btn.configure(state="normal" if ok else "disabled")

    def _on_connect(self) -> None:
        if self.linking:
            return
        self.linking = True
        self.link_btn.configure(state="disabled")
        self.link_status.configure(text="Starting…", text_color=MUTED)

        def work():
            try:
                code, secret = link_start(SERVER_URL, socket.gethostname())
                self.root.after(0, lambda: self._show_code(code))
                import time
                deadline = time.time() + LINK_TIMEOUT_S
                while time.time() < deadline and self.linking:
                    time.sleep(3)
                    key = link_poll(SERVER_URL, code, secret)
                    if key:
                        self.device_key = key
                        self.root.after(0, self._linked_ok)
                        return
                self.root.after(0, lambda: self._link_failed("Link not approved in time. Try again."))
            except Exception as e:
                msg = f"Could not connect: {e}"   # bind now: `e` is deleted when the except block ends
                self.root.after(0, lambda: self._link_failed(msg))

        threading.Thread(target=work, daemon=True).start()

    def _show_code(self, code: str) -> None:
        self.link_status.configure(
            text=f"Enter this code at {SERVER_URL}/bot (signed in, Premium). Waiting for approval…", text_color=MUTED)
        self.code_label.configure(text=code)
        self.code_row.pack(anchor="w", pady=(10, 0))

    def _linked_ok(self) -> None:
        self.linking = False
        self._log("Bot linked to your account.")
        self._refresh_link_state()

    def _link_failed(self, msg: str) -> None:
        self.linking = False
        self.link_status.configure(text=msg, text_color=MUTED)
        self.link_btn.configure(state="normal")

    def _on_unlink(self) -> None:
        if self.running:
            messagebox.showinfo("Stop first", "Stop trading before unlinking.")
            return
        if not messagebox.askyesno("Unlink", "Unlink this bot from your account?"):
            return
        key = self.device_key

        # Revoke it on the server too, so the portal's "Your bot" card clears (it refreshes every 20 s)
        def revoke():
            if key and not unlink_remote(SERVER_URL, key):
                self._log("Couldn't reach Beyond Signal to unlink there. If the portal still shows this PC, "
                          "click Unlink on the Trading Bot page.")
        threading.Thread(target=revoke, daemon=True).start()
        self._forget_link()
        self._log("Bot unlinked from your account.")

    def _link_watch(self) -> None:
        """Every 30 s: is this PC still linked? An unlink in the portal (or by an admin, or linking another PC)
        then shows here without restarting the app. Only a definite "unlinked" from the server clears the key."""
        key = self.device_key
        if key and not self.linking and not self._link_checking:
            self._link_checking = True

            def work():
                try:
                    state = check_link(SERVER_URL, key)
                finally:
                    self._link_checking = False
                if state == "unlinked":
                    self.root.after(0, lambda: self._lost_link(key))
            threading.Thread(target=work, daemon=True).start()
        self.root.after(LINK_CHECK_MS, self._link_watch)

    def _lost_link(self, key: str | None = None) -> None:
        """The server no longer accepts this PC's key: stop trading and go back to "Connect account"."""
        if not self.device_key or (key is not None and key != self.device_key):
            return   # already handled, or the customer re-linked in the meantime
        was_running = self.running
        if was_running:
            self._on_stop()
        self._forget_link()
        self._log("This bot was unlinked from your Beyond Signal account. Connect it again to trade.")
        messagebox.showwarning(
            "Bot unlinked",
            "This bot was unlinked from your Beyond Signal account (from the portal, or another PC was linked)."
            + ("\n\nTrading has stopped. Open positions stay in MetaTrader 5 with their stop loss and take profit."
               if was_running else "")
            + "\n\nClick \"Connect account\" to link it again.",
        )

    def _forget_link(self) -> None:
        """Drop the local key and reset the account / pairs UI (the server side is handled by the caller)."""
        clear_device_key()
        self.device_key = None
        try:
            from config import get_portal
            portal = get_portal()
            if portal is not None:
                portal.set_key(None)
        except Exception:
            pass
        self.allowed_pairs = []
        for w in self.pairs_grid.winfo_children():
            w.destroy()
        self.pair_vars = {}
        self.pair_widgets = []
        self.pair_lot_entries = {}
        self.sel_all_btn.pack_forget()
        self.clr_all_btn.pack_forget()
        self.pairs_hint.configure(text="Connect your account to see the pairs your plan allows.")
        self._refresh_settings_account()
        self._refresh_link_state()
        self._show_main()

    def _select_all(self) -> None:
        for v in self.pair_vars.values():
            v.set(True)

    def _clear_all(self) -> None:
        for v in self.pair_vars.values():
            v.set(False)

    # ── pairs ──────────────────────────────────────────────────────────────────
    def _load_pairs_async(self) -> None:
        if self.allowed_pairs or not self.device_key:
            return

        def work():
            try:
                pairs = fetch_plan_pairs(SERVER_URL, self.device_key)
            except Exception:
                pairs = []
            self.root.after(0, lambda: self._render_pairs(pairs))

        threading.Thread(target=work, daemon=True).start()

    def _render_pairs(self, pairs: list[str]) -> None:
        self.allowed_pairs = pairs
        for w in self.pairs_grid.winfo_children():
            w.destroy()
        self.pair_vars = {}
        self.pair_widgets = []
        self.pair_lot_entries = {}
        if not pairs:
            self.sel_all_btn.pack_forget()
            self.clr_all_btn.pack_forget()
            self.pairs_hint.configure(text="No pairs available yet — check your plan includes the Trading Bot.")
            return
        self.pairs_hint.configure(text="Your plan allows these. Tick the ones to trade. Lot: leave empty to use "
                                       "your default lot, or type one for that pair.")
        self.sel_all_btn.pack(side="right", padx=(6, 0))
        self.clr_all_btn.pack(side="right")
        chosen = set(self._saved_pairs) if getattr(self, "_saved_pairs", None) else set(pairs)
        self._pair_imgs = []
        self.pairs_grid.columnconfigure((0, 1), weight=1)
        for i, p in enumerate(pairs):
            var = tk.BooleanVar(value=p in chosen)
            self.pair_vars[p] = var
            cell = ctk.CTkFrame(self.pairs_grid, fg_color="transparent")
            cell.grid(row=i // 2, column=i % 2, sticky="ew", padx=4, pady=3)
            cb = ctk.CTkCheckBox(cell, text="", variable=var, onvalue=True, offvalue=False, width=22,
                                 checkbox_width=18, checkbox_height=18, corner_radius=5,
                                 fg_color=TEAL, hover_color=TEAL_HOVER)
            cb.pack(side="left")
            self._pair_icon(cell, p).pack(side="left", padx=(2, 8))
            # This pair's own lot; empty = the default lot (shown greyed as the placeholder)
            lot_entry = ctk.CTkEntry(cell, width=62, height=30, corner_radius=8, justify="center",
                                     placeholder_text="default", font=ctk.CTkFont(size=12))
            saved_lot = getattr(self, "_saved_pair_lots", {}).get(p)
            if saved_lot:
                lot_entry.insert(0, saved_lot)
            lot_entry.pack(side="right", padx=(6, 0))
            ctk.CTkLabel(cell, text="Lot", text_color=FAINT, font=ctk.CTkFont(size=10)).pack(side="right")
            self.pair_lot_entries[p] = lot_entry
            self.pair_widgets.append(lot_entry)
            name = pair_icons.display_name(p)
            txt = ctk.CTkFrame(cell, fg_color="transparent")
            txt.pack(side="left", fill="x", expand=True)
            ctk.CTkLabel(txt, text=name, font=ctk.CTkFont(size=12, weight="bold"), anchor="w",
                         text_color=INK).pack(anchor="w")
            if name != p:
                ctk.CTkLabel(txt, text=p, font=ctk.CTkFont(size=10), text_color=FAINT, anchor="w").pack(anchor="w")
            self.pair_widgets.append(cb)

    def _pair_icon(self, parent, symbol: str) -> ctk.CTkLabel:
        path = pair_icons.logo_path(symbol)
        if path:
            try:
                img = ctk.CTkImage(Image.open(path), size=(24, 24))
                self._pair_imgs.append(img)
                return ctk.CTkLabel(parent, text="", image=img, width=24)
            except Exception:
                pass
        return ctk.CTkLabel(parent, text=symbol[:2].upper(), width=24, height=24, corner_radius=6,
                            fg_color=NEUTRAL_BG, text_color=NEUTRAL_INK, font=ctk.CTkFont(size=10, weight="bold"))

    # ── start / stop ───────────────────────────────────────────────────────────
    def _on_start(self) -> None:
        data = self._collect()
        if not self.device_key:
            messagebox.showerror("Connect first", "Connect your Beyond Signal account first.")
            return
        err = self._limits_error(data)
        if err:
            messagebox.showerror("Check your settings", err)
            return
        save_settings(data)

        self.start_btn.configure(state="disabled")
        self.status_label.configure(text="Starting…", text_color=WARN_INK)
        threading.Thread(target=self._start_worker, args=(data,), daemon=True).start()

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def _prepare_settings(self, data: dict):
        """Customer settings + the server's locked rules, shared by Start trading and Run test trade."""
        s = get_settings()
        s.portal_mode = True
        s.signaltrade_url = SERVER_URL
        # No MT5 credentials: the bot attaches to the terminal the customer already has open (see mt5_service.connect_mt5)
        s.mt5_login = 0
        s.mt5_password = ""
        s.mt5_server = ""
        s.lot_size = data["lot_size"]
        s.allowed_symbols = pairs_to_trade(data["pairs"], self.allowed_pairs) or list(self.allowed_pairs)

        # Customer defaults that match the live VPS, in case the server's rules don't send them (older servers
        # didn't): config.py's built-in gold days are Mon-Wed only, which skipped every gold signal Thu-Sat.
        s.xauusd_allowed_weekdays = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday"]
        s.signaltrade_poll_interval = 2.0

        cfg = fetch_config(SERVER_URL, self.device_key)
        if not version_ok(cfg.get("minClientVersion", "0")):
            raise RuntimeError("This bot is out of date. Download the latest version from the portal.")
        # The trading engine's portal client is created once per app run. Give it THIS key: after an unlink and
        # re-link without restarting, it still held the old, revoked key and every poll said "no longer linked".
        from config import get_portal
        get_portal().set_key(self.device_key)
        for k, v in (cfg.get("rules") or {}).items():
            if hasattr(s, k):
                setattr(s, k, v)
        s.min_lot = float(cfg.get("minLot", s.min_lot))
        s.max_lot = float(cfg.get("maxLot", s.max_lot))
        s.lot_size = clamp_lot(s.lot_size, s.min_lot, s.max_lot)

        err = self._limits_error(data)
        if err:
            raise RuntimeError(err)

        # The customer's lot per pair (empty box = the default lot), kept inside the server's lot limits
        lots, _ = parse_pair_lots(data.get("pair_lots"))
        s.pair_lots = {p: clamp_lot(v, s.min_lot, s.max_lot) for p, v in lots.items() if p in s.allowed_symbols}
        logging.getLogger("lots").info(
            "Lot sizes: "
            + " · ".join(f"{p} {s.pair_lots.get(p, s.lot_size):g}" for p in s.allowed_symbols)
            + f" (default {s.lot_size:g})"
        )

        # The customer's adaptive SL & TP: on/off, early protection, lock % per step (replace the server's ladder)
        locks, _ = parse_ladder(data.get("ladder"), bool(data.get("early_on"))) if data.get("adaptive_on") else ({}, None)
        for k, v in ladder_rules(data.get("adaptive_on", True), data.get("early_on", True), locks).items():
            setattr(s, k, v)
        if not s.adaptive_sl_tp_enabled:
            logging.getLogger("ladder").info("Adaptive SL & TP: off — trades keep the signal's stop loss and TP1")
        else:
            steps = [(t, getattr(s, setting)) for k, setting, t, _ in LADDER_STEPS
                     if s.early_risk_reduction_enabled or not k.startswith("early_step")]
            logging.getLogger("ladder").info(
                "Adaptive SL & TP: on"
                + ("" if s.early_risk_reduction_enabled else " (early protection off)")
                + " · locks " + ", ".join(f"{t}%→{lock:.0%}" for t, lock in steps)
                + f" · trail {s.trailing_sl_pct:.0%}"
            )

        # The customer's own daily limits replace the server's daily profit target / drawdown rules
        profit = parse_limit_usd(data["profit_target_usd"]) or DEFAULT_PROFIT_TARGET_USD
        loss = parse_limit_usd(data["loss_limit_usd"]) or DEFAULT_LOSS_LIMIT_USD
        for k, v in daily_limit_rules(data["profit_target_on"], profit, data["loss_limit_on"], loss).items():
            setattr(s, k, v)
        logging.getLogger("limits").info(
            "Daily limits: profit target "
            + (f"${profit:,.2f}" if data["profit_target_on"] else "off (no limit)")
            + " · loss limit "
            + (f"${loss:,.2f}" if data["loss_limit_on"] else "off (no limit)")
        )
        return s

    def _start_worker(self, data: dict) -> None:
        try:
            self._prepare_settings(data)

            from mt5_service import connect_mt5, load_active_trades
            from signal_watcher import start_watcher
            from trade_monitor import start_monitor

            # Connect to MT5, load state and launch the watcher/monitor ON the engine loop, so
            # the async tasks have a running loop and every MT5 call stays on one thread. result()
            # waits here, so a connect error or hang surfaces as a clear "Could not start" instead
            # of leaving the UI stuck on "Starting…".
            async def _begin():
                connect_mt5()
                load_active_trades()
                start_monitor()
                start_watcher()

            asyncio.run_coroutine_threadsafe(_begin(), self.loop).result(timeout=60)
            self.root.after(0, self._started_ok)
        except Exception as e:   # incl. PlanEnded / Unlinked
            msg = str(e) or type(e).__name__   # bind now: `e` is deleted when the except block ends, before Tk runs this
            self.root.after(0, lambda: self._start_failed(msg))

    def _started_ok(self) -> None:
        self.running = True
        self.status_label.configure(text="● Running — trading the signals", text_color=GREEN)
        self.start_btn.configure(text="■  Stop trading", command=self._on_stop, state="normal",
                                 fg_color=STOP_RED, hover_color=STOP_RED_HOVER)
        self._set_conn_pill("running")
        self._set_inputs_enabled(False)
        self._set_log_running(True)

    def _start_failed(self, msg: str) -> None:
        self.status_label.configure(text="Stopped", text_color=MUTED)
        self.start_btn.configure(state="normal")
        messagebox.showerror("Could not start", msg)

    # ── test trade ─────────────────────────────────────────────────────────────
    def _on_test(self) -> None:
        if self.testing:
            return
        if not self.device_key:
            messagebox.showerror("Connect first", "Connect your Beyond Signal account first.")
            return
        data = self._collect()
        pairs = pairs_to_trade(data["pairs"], self.allowed_pairs)
        if not pairs:
            messagebox.showerror("No pair ticked", "Tick at least one pair to test.")
            return
        err = self._limits_error(data)
        if err:
            messagebox.showerror("Check your settings", err)
            return
        lots, _ = parse_pair_lots(data["pair_lots"])
        lot_list = ", ".join(f"{p} {lots.get(p, data['lot_size']):g}" for p in pairs)
        if not messagebox.askokcancel(
            "Run test trade",
            "This checks that signals reach this PC, then places one REAL trade in MetaTrader 5 and closes it "
            "straight away:\n\n"
            f"  • BUY on the first open market among: {lot_list} (lots)\n"
            "  • dummy stop loss / take profit 1% away\n"
            "  • closed within a second\n\n"
            "It costs about the spread on that lot. Make sure MetaTrader 5 is open and logged in.\n\nRun it now?",
        ):
            return
        save_settings(data)
        self.testing = True
        self.test_btn.configure(state="disabled", text="Testing…")
        self.start_btn.configure(state="disabled")
        threading.Thread(target=self._test_worker, args=(data,), daemon=True).start()

    def _test_worker(self, data: dict) -> None:
        log = logging.getLogger("test")
        was_running = self.running
        lines: list[str] = []
        signals_ok = trade_ok = False
        stage = "Account"
        try:
            if not was_running:
                self._prepare_settings(data)   # also proves the account link + server rules work
            pairs = list(get_settings().allowed_symbols)
            stage = "Trade"

            import httpx
            from config import get_portal
            from mt5_service import connect_mt5, disconnect_mt5, run_test_trade

            # 1. Signals: one request to Beyond Signal, exactly as the signal watcher makes it
            async def _signals():
                async with httpx.AsyncClient() as c:
                    return await get_portal().fetch_signals(c, pairs)

            try:
                sigs = asyncio.run_coroutine_threadsafe(_signals(), self.loop).result(timeout=30)
                got = ", ".join(
                    f"{k} {((v or {}).get('aiSignal') or {}).get('signal', '?')}" for k, v in sigs.items()
                ) or "connected, no signal published for your pairs right now"
                lines.append(f"✓ Signals: received from Beyond Signal ({got})")
                log.info(f"TEST: signals OK — {got}")
                signals_ok = True
            except Exception as e:
                reason = f"{type(e).__name__}: {e}".rstrip(": ")
                lines.append(f"✗ Signals: could not get signals from Beyond Signal ({reason})")
                log.error(f"TEST: signals FAILED — {reason}")

            # 2. Execution: open + close one dummy trade, on the engine loop (the thread the trading engine uses)
            async def _trade():
                if not was_running:
                    connect_mt5()
                try:
                    return run_test_trade(pairs)
                finally:
                    if not was_running:
                        disconnect_mt5()

            res = asyncio.run_coroutine_threadsafe(_trade(), self.loop).result(timeout=90)
            lines.append(f"✓ Trade: opened #{res['ticket']} BUY {res['volume']} {res['symbol']} at {res['open_price']}")
            if res.get("closed"):
                pnl = "" if res.get("pnl") is None else f" (result {res['pnl']:+.2f} USD, the spread cost)"
                lines.append(f"✓ Closed straight away{pnl}")
                trade_ok = True
            else:
                lines.append("⚠ The test position could NOT be closed automatically. Close it now in "
                             f"MetaTrader 5 (ticket #{res['ticket']}).")
        except Exception as e:
            lines.append(f"✗ {stage}: {e}")
            log.error(f"TEST: {stage.lower()} FAILED — {e}")
        self.root.after(0, lambda: self._test_done(signals_ok and trade_ok, lines))

    def _test_done(self, ok: bool, lines: list[str]) -> None:
        self.testing = False
        self.test_btn.configure(state="normal", text="Run test trade")
        if self.running:
            self.start_btn.configure(state="normal")
        else:
            self._update_start_enabled()
        body = "\n".join(lines)
        if ok:
            messagebox.showinfo("Test passed", body + "\n\nThis PC can receive signals and execute trades.")
        else:
            messagebox.showerror("Test failed", body)

    def _on_stop(self) -> None:
        self._stop()
        self.status_label.configure(text="Stopped", text_color=MUTED)
        self.start_btn.configure(text="▶  Start trading", command=self._on_start,
                                 fg_color=TEAL, hover_color=TEAL_HOVER)
        self._set_conn_pill("linked" if self.device_key else "off")
        self._set_inputs_enabled(True)
        self._set_log_running(False)
        self._update_start_enabled()

    def _stop(self) -> None:
        if not self.running:
            return
        self.running = False
        try:
            from signal_watcher import stop_watcher
            from trade_monitor import stop_monitor
            from mt5_service import disconnect_mt5

            # Cancel the tasks and disconnect on the engine loop (same thread they run on).
            async def _end():
                stop_watcher()
                stop_monitor()
                disconnect_mt5()

            asyncio.run_coroutine_threadsafe(_end(), self.loop).result(timeout=15)
        except Exception as e:
            self._log(f"Error while stopping: {e}")

    def _set_inputs_enabled(self, on: bool) -> None:
        state = "normal" if on else "disabled"
        for w in (*self.entries, *self.pair_widgets, *self.limit_checks, self.link_btn, self.sel_all_btn,
                  self.clr_all_btn):
            try:
                w.configure(state=state)
            except Exception:
                pass
        self._sync_limit_entries()   # an unticked limit's amount stays greyed out
        self._sync_ladder()          # the settings page's adaptive SL & TP too

    def _show_whats_new(self, notes: list[str]) -> None:
        """Once per update: what changed in this version (from CHANGELOG.md)."""
        win = ctk.CTkToplevel(self.root)
        win.title("What's new")
        win.configure(fg_color=SURFACE)
        win.resizable(False, False)
        win.transient(self.root)
        box = ctk.CTkFrame(win, fg_color="transparent")
        box.pack(fill="both", expand=True, padx=22, pady=(18, 16))
        ctk.CTkLabel(box, text=" UPDATED ", fg_color=TEAL_TINT, text_color=TEAL_INK, corner_radius=6,
                     font=ctk.CTkFont(size=10, weight="bold")).pack(anchor="w")
        ctk.CTkLabel(box, text=f"What's new in v{CLIENT_VERSION}", text_color=INK,
                     font=ctk.CTkFont(size=17, weight="bold")).pack(anchor="w", pady=(8, 0))
        ctk.CTkLabel(box, text="Your settings and linked account are kept.", text_color=MUTED,
                     font=ctk.CTkFont(size=12)).pack(anchor="w", pady=(0, 10))
        for n in notes:
            ctk.CTkLabel(box, text=f"•  {n}", text_color=INK, font=ctk.CTkFont(size=13), anchor="w",
                         justify="left", wraplength=340).pack(anchor="w", fill="x", pady=3)
        ctk.CTkButton(box, text="Got it", command=win.destroy, height=38, corner_radius=10, fg_color=TEAL,
                      hover_color=TEAL_HOVER, font=ctk.CTkFont(size=14, weight="bold")).pack(fill="x", pady=(14, 0))
        win.update_idletasks()
        x = self.root.winfo_rootx() + (self.root.winfo_width() - win.winfo_width()) // 2
        y = self.root.winfo_rooty() + (self.root.winfo_height() - win.winfo_height()) // 3
        win.geometry(f"+{max(x, 0)}+{max(y, 0)}")
        win.grab_set()
        win.focus_force()

    def _on_close(self) -> None:
        # Closing the window stops the bot (the customer's choice): no hidden background trading.
        if self.running and not messagebox.askokcancel("Quit", "This will stop the bot and close any monitoring. Quit?"):
            return
        self._stop()
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.root.destroy()


def run_app() -> None:
    ctk.set_appearance_mode("light")  # clean light look; matches the portal
    root = ctk.CTk()
    BotApp(root)
    root.mainloop()


if __name__ == "__main__":
    run_app()
