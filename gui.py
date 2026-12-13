"""
gui.py - Tkinter/ttk desktop interface of Bewerbung Attach Assistant.

Threading model: all Gmail and file operations run on ONE background worker
thread (so Gmail calls are serialised and the window never freezes).
Results are handed back to the Tk main thread through a queue that is polled
with `after()`.  Tk widgets are only touched on the main thread.

Every modal question goes through an overridable `ask_*` / `show_*` method,
which keeps the workflow testable.
"""

from __future__ import annotations

import gc
import json
import logging
import os
import queue
import re
import subprocess
import sys
import threading
import tkinter as tk
import time
import traceback
from concurrent.futures import Future
from datetime import datetime, timedelta
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Any, Callable

from auto_sender import AUTH, DRY_RUN, IDLE, PROBLEM, SENT, WAITING, AutoResult, AutoSender
from bulk_runner import STATE_TEXT as BULK_STATE_TEXT, BulkRunner
from bereiche import curated_paths, guess_bereich, BereichStore, is_missing
from pflege_csv import PRIORITIES, CsvRunner, curate, read_csv, write_curated_csv, write_workbook
from attachment_manager import (
    AttachError,
    AttachmentManager,
    AttachPlan,
    AttachResult,
    DraftChangedError,
    DuplicateAttachmentError,
    LocalFileChangedError,
)
from config import APP_NAME, APP_VERSION, Config
from database import (
    SEND_FAILED,
    SEND_SENT,
    Database,
    HistoryRecord,
    INCOMPLETE_STATUSES,
    STATUS_ALREADY_ATTACHED,
    STATUS_DRY_RUN,
    STATUS_FAILED,
    STATUS_IN_PROGRESS,
    STATUS_SUCCESS,
    STATUS_UNVERIFIED,
)
from file_scanner import FileScanner, PdfFile, ScanError, ScanResult
from filename_parser import FilenameParser, ParseResult
from gmail_client import (
    CredentialsFileError,
    DraftInfo,
    GmailAuthError,
    GmailClient,
    GmailError,
    human_size,
    install_client_secret_file,
    revoke_token,
)
from logging_setup import SecretRedactingFilter
from matching_engine import (
    MULTIPLE,
    NO_MATCH,
    POSSIBLE,
    SINGLE_POSSIBLE,
    SINGLE_STRONG,
    STRONG,
    WEAK,
    WEAK_ONLY,
    DraftMatch,
    MatchingEngine,
    MatchOutcome,
)
from secure_storage import TokenStore
from sound import play_success_sound

log = logging.getLogger(__name__)

COLORS = {
    # warm paper workspace, navy ink sidebar, amber highlight, royal-blue action
    "bg": "#f6f4ef",
    "card": "#ffffff",
    "border": "#e5e0d6",
    "text": "#1b2233",
    "muted": "#6a7182",
    "header": "#1b2a52",           # section titles
    "header_text": "#ffffff",
    "header_sub": "#c7d4e6",
    "side": "#151c2e",
    "side_hover": "#1e2740",
    "side_active": "#252f4d",
    "side_text": "#e8eaf0",
    "side_muted": "#8e96aa",
    "amber": "#f0a43a",
    "accent": "#2b4ac7",
    "accent_active": "#213a9e",
    "success": "#1f7a4d",
    "success_active": "#17603c",
    "danger": "#c2362b",
    "disabled_bg": "#eeebe4",
    "disabled_fg": "#a3a7b1",
    "ok_bg": "#e7f4ec", "ok_fg": "#14532d",
    "warn_bg": "#fdf1dc", "warn_fg": "#7a4500",
    "stop_bg": "#fbe7e4", "stop_fg": "#7f1d1d",
    "info_bg": "#e8edfb", "info_fg": "#1b2a6b",
    "neutral_bg": "#efece5", "neutral_fg": "#3e4a59",
}

BANNER_ICONS = {"ok": "✔", "warn": "⚠", "stop": "✖", "info": "ℹ", "neutral": "•"}


# --------------------------------------------------------------------------
# Background worker
# --------------------------------------------------------------------------

class Worker:
    """Runs callables one at a time on a single background thread; results
    come back to the Tk thread via poll().

    The thread is a daemon thread: if the window is closed while a task is
    still waiting (e.g. for the browser sign-in), the process can exit
    immediately.  Interrupted Gmail updates are detected via the write-ahead
    history record at the next start."""

    def __init__(self) -> None:
        self._tasks: "queue.Queue[tuple | None]" = queue.Queue()
        self._results: "queue.Queue[tuple]" = queue.Queue()
        self.pending = 0
        self._thread = threading.Thread(target=self._run, name="bewerbung-worker", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while True:
            item = self._tasks.get()
            if item is None:
                return
            fn, on_done = item
            future: Future = Future()
            try:
                future.set_result(fn())
            except BaseException as exc:  # handed to the Tk thread
                future.set_exception(exc)
            self._results.put(("done", on_done, future))
            del item, fn, on_done, future

    def submit(self, fn: Callable[[], Any], on_done: Callable[[Future], None]) -> None:
        self.pending += 1
        self._tasks.put((fn, on_done))

    def post(self, callback: Callable[..., None], *args: Any) -> None:
        """Thread-safe: schedule callback(*args) on the Tk thread."""
        self._results.put(("call", callback, args))

    def poll(self) -> None:
        while True:
            try:
                kind, callback, payload = self._results.get_nowait()
            except queue.Empty:
                return
            if kind == "done":
                self.pending -= 1
                callback(payload)
            else:
                callback(*payload)

    def shutdown(self) -> None:
        self._tasks.put(None)


class QueueLogHandler(logging.Handler):
    """Forwards (redacted) log lines to the activity log tab."""

    def __init__(self, sink: "queue.Queue[str]"):
        super().__init__(level=logging.INFO)
        self.sink = sink
        self.addFilter(SecretRedactingFilter())
        self.setFormatter(logging.Formatter("%(asctime)s  %(levelname)s  %(message)s", "%H:%M:%S"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.sink.put_nowait(self.format(record))
        except Exception:  # pragma: no cover
            pass


def open_in_file_manager(path: Path) -> None:
    try:
        if sys.platform == "win32":
            os.startfile(str(path))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(path)])
        else:
            subprocess.Popen(["xdg-open", str(path)])
    except Exception as exc:
        messagebox.showerror(APP_NAME, f"Could not open {path}:\n{exc}")


# --------------------------------------------------------------------------
# Styling
# --------------------------------------------------------------------------

def _setup_style(root: tk.Tk) -> dict[str, str]:
    import tkinter.font as tkfont

    available = set(tkfont.families(root))

    def pick(*names: str) -> str:
        return next((n for n in names if n in available), tkfont.nametofont("TkDefaultFont").actual("family"))

    family = pick("Segoe UI Variable Text", "Segoe UI", "Helvetica Neue", "Inter", "DejaVu Sans")
    display = pick("Segoe UI Variable Display", "Segoe UI Semibold", "Segoe UI", "Helvetica Neue", "DejaVu Sans")
    for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont", "TkCaptionFont"):
        try:
            tkfont.nametofont(name).configure(family=family, size=10)
        except tk.TclError:
            pass
    fonts = {
        "family": family,
        "display": display,
        "title": (display, 19, "bold"),
        "brand": (display, 15, "bold"),
        "nav": (family, 11),
        "nav_on": (family, 11, "bold"),
        "subtitle": (family, 10),
        "section": (family, 11, "bold"),
        "bold": (family, 10, "bold"),
        "normal": (family, 10),
        "small": (family, 9),
        "mono": ("Consolas" if sys.platform == "win32" else "DejaVu Sans Mono", 9),
    }

    style = ttk.Style(root)
    style.theme_use("clam")
    c = COLORS
    root.configure(background=c["bg"])
    style.configure(".", background=c["bg"], foreground=c["text"], font=fonts["normal"])
    style.configure("TFrame", background=c["bg"])
    style.configure("Card.TFrame", background=c["card"])
    style.configure("TLabel", background=c["bg"], foreground=c["text"])
    style.configure("Card.TLabel", background=c["card"], foreground=c["text"])
    style.configure("CardMuted.TLabel", background=c["card"], foreground=c["muted"], font=fonts["small"])
    style.configure("CardKey.TLabel", background=c["card"], foreground=c["muted"], font=fonts["normal"])
    style.configure("CardValue.TLabel", background=c["card"], foreground=c["text"], font=fonts["bold"])
    style.configure("Muted.TLabel", background=c["bg"], foreground=c["muted"], font=fonts["small"])
    style.configure("Header.TFrame", background=c["header"])
    style.configure("HeaderTitle.TLabel", background=c["header"], foreground=c["header_text"], font=fonts["title"])
    style.configure("HeaderSub.TLabel", background=c["header"], foreground=c["header_sub"], font=fonts["subtitle"])
    for pill, bg, fg in (("PillOn", "#173a2c", "#86e2ae"), ("PillOff", c["side_active"], "#b4bccd"),
                         ("PillWarn", "#3b311e", "#f5c66b"), ("PillDry", "#3b311e", "#f5c66b"),
                         ("PillLive", "#47222a", "#ff9f9f")):
        style.configure(f"{pill}.TLabel", background=bg, foreground=fg, font=fonts["bold"], padding=(10, 6),
                        wraplength=196)
    style.configure("Side.TFrame", background=c["side"])
    style.configure("SideBrand.TLabel", background=c["side"], foreground="#ffffff", font=fonts["brand"])
    style.configure("SideMuted.TLabel", background=c["side"], foreground=c["side_muted"], font=fonts["small"])
    style.configure("SideAmber.TFrame", background=c["amber"])
    for nav, bg, fg, font in (("Nav", c["side"], c["side_text"], fonts["nav"]),
                              ("NavOn", c["side_active"], "#ffffff", fonts["nav_on"])):
        style.configure(f"{nav}.TButton", background=bg, foreground=fg, bordercolor=bg, lightcolor=bg, darkcolor=bg,
                        focuscolor=bg, font=font, anchor="w", padding=(18, 10), relief="flat")
        style.map(f"{nav}.TButton", background=[("pressed", c["side_active"]), ("active", c["side_hover"]
                                                                                   if nav == "Nav" else bg)],
                  bordercolor=[("active", c["side_hover"] if nav == "Nav" else bg)],
                  lightcolor=[("active", c["side_hover"] if nav == "Nav" else bg)],
                  darkcolor=[("active", c["side_hover"] if nav == "Nav" else bg)])
    style.configure("PageTitle.TLabel", background=c["bg"], foreground=c["text"], font=fonts["title"])
    style.configure("PageSub.TLabel", background=c["bg"], foreground=c["muted"], font=fonts["normal"])
    style.configure("Next.TLabel", background="#fff4e0", foreground="#6b4a12", font=fonts["section"],
                    padding=(14, 10))
    style.layout("Side.TNotebook.Tab", [])              # pages are chosen in the sidebar
    style.configure("Side.TNotebook", background=c["bg"], borderwidth=0, tabmargins=0, bordercolor=c["bg"],
                    lightcolor=c["bg"], darkcolor=c["bg"])
    style.layout("Side.TNotebook", [("Notebook.client", {"sticky": "nswe"})])

    style.configure("Card.TLabelframe", background=c["card"], bordercolor=c["border"], lightcolor=c["card"],
                    darkcolor=c["card"], relief="solid", borderwidth=1, padding=(16, 40, 16, 14),
                    labelmargins=0)
    style.configure("CardBox.TFrame", background=c["card"], bordercolor=c["border"], lightcolor=c["card"],
                    darkcolor=c["card"], relief="solid", borderwidth=1)
    style.configure("CardTitle.TLabel", background=c["card"], foreground=c["header"], font=fonts["section"])
    style.configure("Card.TLabelframe.Label", background=c["card"], foreground=c["header"], font=fonts["section"])
    style.configure("Card.TCheckbutton", background=c["card"], foreground=c["text"])
    style.map("Card.TCheckbutton", background=[("active", c["card"])])
    style.configure("Card.TRadiobutton", background=c["card"], foreground=c["text"])
    style.map("Card.TRadiobutton", background=[("active", c["card"])])

    style.configure("TButton", padding=(14, 7), background="#ffffff", foreground=c["text"],
                    bordercolor="#d8d2c6", focuscolor=c["accent"], lightcolor="#ffffff", darkcolor="#ffffff")
    style.map("TButton",
              background=[("disabled", c["disabled_bg"]), ("pressed", "#ebe6dc"), ("active", "#f4f1ea")],
              foreground=[("disabled", c["disabled_fg"])])
    for name, base, active in (("Accent", c["accent"], c["accent_active"]),
                               ("Success", c["success"], c["success_active"]),
                               ("Danger", c["danger"], "#991b1b")):
        style.configure(f"{name}.TButton", background=base, foreground="#ffffff", bordercolor=base,
                        lightcolor=base, darkcolor=base, font=fonts["bold"], padding=(18, 9))
        style.map(f"{name}.TButton",
                  background=[("disabled", c["disabled_bg"]), ("pressed", active), ("active", active)],
                  foreground=[("disabled", c["disabled_fg"])],
                  bordercolor=[("disabled", c["border"])])

    for kind in ("ok", "warn", "stop", "info", "neutral"):
        style.configure(f"Banner{kind.title()}.TLabel", background=c[f"{kind}_bg"], foreground=c[f"{kind}_fg"],
                        font=fonts["bold"], padding=(12, 9))

    style.configure("Treeview", background="#ffffff", fieldbackground="#ffffff", foreground=c["text"],
                    rowheight=26, bordercolor=c["border"])
    style.configure("Treeview.Heading", background="#f3f0ea", foreground=c["muted"], font=fonts["bold"],
                    relief="flat", padding=(8, 6), bordercolor=c["border"], lightcolor="#f3f0ea", darkcolor="#f3f0ea")
    style.map("Treeview", background=[("selected", "#e3e9fb")], foreground=[("selected", c["text"])])
    style.configure("TNotebook", background=c["bg"], borderwidth=0, tabmargins=(0, 4, 0, 0))
    style.configure("TNotebook.Tab", padding=(16, 8), font=fonts["bold"], background=c["bg"],
                    foreground=c["muted"], bordercolor=c["border"], lightcolor=c["bg"])
    style.map("TNotebook.Tab", background=[("selected", c["card"]), ("active", "#efebe3")],
              foreground=[("selected", c["accent"])])
    style.configure("Status.TFrame", background="#efece5")
    style.configure("Status.TLabel", background="#efece5", foreground=c["muted"], font=fonts["small"])
    style.configure("Horizontal.TProgressbar", background=c["accent"], troughcolor="#ece8e0",
                    bordercolor="#ece8e0", lightcolor=c["accent"], darkcolor=c["accent"], thickness=10)
    style.configure("TEntry", fieldbackground="#ffffff", bordercolor="#d8d2c6", lightcolor="#ffffff")
    style.configure("TCombobox", fieldbackground="#ffffff", bordercolor="#d8d2c6", lightcolor="#ffffff",
                    arrowcolor=c["muted"])
    style.map("TCombobox", fieldbackground=[("readonly", "#ffffff")], selectbackground=[("readonly", "#ffffff")],
              selectforeground=[("readonly", c["text"])])
    for check in ("TCheckbutton", "Card.TCheckbutton", "TRadiobutton", "Card.TRadiobutton"):
        style.configure(check, indicatorbackground="#ffffff", indicatorforeground=c["accent"],
                        upperbordercolor="#c9c2b4", lowerbordercolor="#c9c2b4")
        style.map(check, indicatorbackground=[("selected", "#ffffff"), ("pressed", "#eef1fb")])
    style.configure("TSpinbox", fieldbackground="#ffffff", bordercolor="#d8d2c6", lightcolor="#ffffff",
                    arrowcolor=c["muted"])
    return fonts


# --------------------------------------------------------------------------
# Dialogs
# --------------------------------------------------------------------------

class _ModalDialog(tk.Toplevel):
    """Base class for modal dialogs centred over the main window."""

    def __init__(self, parent: tk.Misc, title: str):
        super().__init__(parent)
        self.withdraw()
        self.title(title)
        self.configure(background=COLORS["card"])
        self.transient(parent.winfo_toplevel())
        self.resizable(True, True)
        self.result: Any = None
        self.protocol("WM_DELETE_WINDOW", self.cancel)
        self.bind("<Escape>", lambda _e: self.cancel())

    def show(self) -> Any:
        self.update_idletasks()
        parent = self.master.winfo_toplevel()
        width = max(self.winfo_reqwidth(), 420)
        height = self.winfo_reqheight()
        x = parent.winfo_rootx() + max(0, (parent.winfo_width() - width) // 2)
        y = parent.winfo_rooty() + max(0, (parent.winfo_height() - height) // 3)
        self.geometry(f"+{x}+{y}")
        self.deiconify()
        self.lift()
        try:
            self.grab_set()
        except tk.TclError:
            pass
        self.focus_force()
        self.wait_window(self)
        # Collect the dialog's Tk variables now, on the Tk thread.  (If the
        # cyclic garbage collector ran later on the worker thread, Tkinter
        # would try to call Tcl from the wrong thread.)
        gc.collect()
        return self.result

    def cancel(self) -> None:
        self.result = None
        self.destroy()


class ConfirmAttachDialog(_ModalDialog):
    """Final confirmation listing everything that will happen."""

    def __init__(self, parent: tk.Misc, plan: AttachPlan, match: DraftMatch | None,
                 dry_run: bool, manual: bool, fonts: dict, send: bool = False):
        super().__init__(parent, "Dry run - preview only" if dry_run else
                         ("Confirm attachment and sending" if send else "Confirm attachment"))
        frame = ttk.Frame(self, style="Card.TFrame", padding=20)
        frame.pack(fill="both", expand=True)

        if dry_run:
            heading = "Dry run: check what WOULD happen (Gmail is not modified)"
        elif send:
            heading = "Attach this PDF and SEND the e-mail now?"
        else:
            heading = "Attach this PDF to the Gmail draft?"
        ttk.Label(frame, text=heading, style="Card.TLabel", font=fonts["section"]).grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(0, 12))

        draft = plan.draft
        existing = (", ".join(a.describe() for a in plan.existing_attachments)
                    if plan.existing_attachments else "(none)")
        rows = [
            ("PDF file", f"{plan.pdf.name}  ({human_size(plan.pdf.size)})"),
            ("Extracted company", plan.company),
            ("Gmail recipient", draft.recipients_display()),
            ("Gmail subject", draft.subject or "(no subject)"),
            ("Draft last saved", draft.date_display),
            ("Existing attachments", existing),
            ("New attachment", f"{plan.pdf.name}  ({human_size(plan.pdf.size)}, application/pdf)"),
        ]
        if match is not None:
            rows.append(("Why this draft", f"{match.strength_label}: {match.evidence_summary()}"))
        for index, (key, value) in enumerate(rows, start=1):
            ttk.Label(frame, text=key + ":", style="CardKey.TLabel").grid(
                row=index, column=0, sticky="nw", padx=(0, 14), pady=3)
            ttk.Label(frame, text=value, style="CardValue.TLabel", wraplength=560, justify="left").grid(
                row=index, column=1, sticky="nw", pady=3)

        if send and not dry_run:
            notes = ["The PDF is added and then the e-mail is SENT immediately to the recipient above.",
                     "A sent e-mail cannot be recalled."]
        elif send:
            notes = ["Dry run: nothing is attached and nothing is sent."]
        else:
            notes = ["Only the attachment is added. The e-mail will NOT be sent."]
        notes.append("The text, formatting and existing attachments of the draft stay unchanged.")
        if not dry_run:
            notes.append("Tip: close this draft in Gmail (browser/app) first, otherwise Gmail's "
                         "autosave could overwrite the change.")
        notes += [f"Note: {w}" for w in plan.warnings]
        banner_style = "BannerInfo.TLabel"
        if manual or (match is not None and match.strength != STRONG):
            banner_style = "BannerWarn.TLabel"
            notes.insert(0, "WARNING: this draft was not identified by a strong match. Make sure "
                            "recipient and subject belong to this company.")
        ttk.Label(frame, text="\n".join(notes), style=banner_style, wraplength=700, justify="left").grid(
            row=len(rows) + 1, column=0, columnspan=2, sticky="ew", pady=(14, 10))

        buttons = ttk.Frame(frame, style="Card.TFrame")
        buttons.grid(row=len(rows) + 2, column=0, columnspan=2, sticky="e")
        ttk.Button(buttons, text="Go back", command=self.cancel).pack(side="right")
        confirm_text = ("Run dry run (no changes)" if dry_run else
                        ("Attach PDF and send e-mail" if send else "Attach PDF to draft"))
        confirm = ttk.Button(buttons, text=confirm_text, style="Success.TButton", command=self._confirm)
        confirm.pack(side="right", padx=(0, 8))
        frame.columnconfigure(1, weight=1)
        confirm.focus_set()

    def _confirm(self) -> None:
        self.result = True
        self.destroy()


class DraftPickerDialog(_ModalDialog):
    """Lists all drafts (ranked by evidence) for manual selection."""

    def __init__(self, parent: tk.Misc, matches: list[DraftMatch], rejected: set[str], company: str):
        super().__init__(parent, "Select a Gmail draft")
        self.geometry("980x480")
        frame = ttk.Frame(self, style="Card.TFrame", padding=16)
        frame.pack(fill="both", expand=True)
        ttk.Label(
            frame, style="Card.TLabel", wraplength=920, justify="left",
            text=(f"All drafts, best matches for '{company}' first. Drafts without a strong match "
                  "need an extra confirmation. The newest draft is never chosen automatically."),
        ).pack(anchor="w", pady=(0, 10))
        columns = ("match", "subject", "recipient", "date", "attachments")
        tree_frame = ttk.Frame(frame, style="Card.TFrame")
        tree_frame.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(tree_frame, columns=columns, show="headings", selectmode="browse")
        for col, title, width, stretch in (("match", "Match", 130, False), ("subject", "Subject", 290, True),
                                           ("recipient", "Recipient", 240, True),
                                           ("date", "Last saved", 140, False),
                                           ("attachments", "Attachments", 110, False)):
            self.tree.heading(col, text=title, anchor="w")
            self.tree.column(col, width=width, minwidth=70, anchor="w", stretch=stretch)
        scroll = ttk.Scrollbar(tree_frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        self._items: dict[str, DraftMatch] = {}
        for match in matches:
            draft = match.draft
            label = match.strength_label + (" (rejected)" if draft.draft_id in rejected else "")
            item = self.tree.insert("", "end", values=(
                label, draft.subject or "(no subject)", draft.primary_recipient(),
                draft.date_display, f"{len(draft.attachments)} file(s)" if draft.attachments else "-",
            ))
            self._items[item] = match
        self.tree.bind("<Double-1>", lambda _e: self._choose())
        self.evidence = ttk.Label(frame, style="CardMuted.TLabel", wraplength=920, justify="left", text="")
        self.evidence.pack(anchor="w", pady=(8, 0))
        self.tree.bind("<<TreeviewSelect>>", self._on_select)
        buttons = ttk.Frame(frame, style="Card.TFrame")
        buttons.pack(fill="x", pady=(10, 0))
        ttk.Button(buttons, text="Cancel", command=self.cancel).pack(side="right")
        ttk.Button(buttons, text="Use selected draft", style="Accent.TButton",
                   command=self._choose).pack(side="right", padx=(0, 8))

    def _on_select(self, _event: Any = None) -> None:
        selection = self.tree.selection()
        if selection:
            self.evidence.configure(text="Evidence: " + self._items[selection[0]].evidence_summary())

    def _choose(self) -> None:
        selection = self.tree.selection()
        if not selection:
            messagebox.showinfo(APP_NAME, "Please select a draft first.", parent=self)
            return
        self.result = self._items[selection[0]]
        self.destroy()


class PdfPickerDialog(_ModalDialog):
    """Choose a specific (older) unprocessed PDF - still one PDF at a time."""

    def __init__(self, parent: tk.Misc, candidates: list[tuple[Path, Any, str]]):
        super().__init__(parent, "Choose a PDF")
        self.geometry("860x420")
        frame = ttk.Frame(self, style="Card.TFrame", padding=16)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, style="Card.TLabel", wraplength=800, justify="left",
                  text="Choose ONE PDF to process. Only files marked 'ready' can be selected.").pack(
            anchor="w", pady=(0, 10))
        tree_frame = ttk.Frame(frame, style="Card.TFrame")
        tree_frame.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(tree_frame, columns=("name", "modified", "size", "status"),
                                 show="headings", selectmode="browse")
        for col, title, width in (("name", "File", 380), ("modified", "Modified", 140),
                                  ("size", "Size", 80), ("status", "Status", 220)):
            self.tree.heading(col, text=title)
            self.tree.column(col, width=width, anchor="w", stretch=True)
        scroll = ttk.Scrollbar(tree_frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        self.tree.tag_configure("blocked", foreground=COLORS["disabled_fg"])
        self._items: dict[str, tuple[Path, str]] = {}
        for path, st, status in candidates:
            modified = datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M")
            item = self.tree.insert("", "end", values=(path.name, modified, human_size(st.st_size), status),
                                    tags=() if status == "ready" else ("blocked",))
            self._items[item] = (path, status)
        self.tree.bind("<Double-1>", lambda _e: self._choose())
        buttons = ttk.Frame(frame, style="Card.TFrame")
        buttons.pack(fill="x", pady=(10, 0))
        ttk.Button(buttons, text="Cancel", command=self.cancel).pack(side="right")
        ttk.Button(buttons, text="Use selected PDF", style="Accent.TButton",
                   command=self._choose).pack(side="right", padx=(0, 8))

    def _choose(self) -> None:
        selection = self.tree.selection()
        if not selection:
            messagebox.showinfo(APP_NAME, "Please select a PDF first.", parent=self)
            return
        path, status = self._items[selection[0]]
        if status != "ready":
            messagebox.showwarning(APP_NAME, f"This PDF cannot be selected:\n{status}", parent=self)
            return
        self.result = path
        self.destroy()


class CompanyDialog(_ModalDialog):
    """Ask for / correct the company name."""

    def __init__(self, parent: tk.Misc, filename: str, explanation: str, initial: str):
        super().__init__(parent, "Company name")
        frame = ttk.Frame(self, style="Card.TFrame", padding=18)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text=filename, style="CardValue.TLabel", wraplength=560).pack(anchor="w")
        ttk.Label(frame, text=explanation, style="Card.TLabel", wraplength=560, justify="left").pack(
            anchor="w", pady=(8, 10))
        ttk.Label(frame, text="Company name (as it appears in the draft):", style="CardKey.TLabel").pack(anchor="w")
        self.var = tk.StringVar(value=initial)
        entry = ttk.Entry(frame, textvariable=self.var, width=60)
        entry.pack(fill="x", pady=(4, 12))
        entry.focus_set()
        entry.select_range(0, "end")
        entry.bind("<Return>", lambda _e: self._ok())
        buttons = ttk.Frame(frame, style="Card.TFrame")
        buttons.pack(fill="x")
        ttk.Button(buttons, text="Cancel", command=self.cancel).pack(side="right")
        ttk.Button(buttons, text="Use this name", style="Accent.TButton", command=self._ok).pack(
            side="right", padx=(0, 8))

    def _ok(self) -> None:
        value = " ".join(self.var.get().split())
        if not value:
            messagebox.showwarning(APP_NAME, "Please enter a company name.", parent=self)
            return
        self.result = value
        self.destroy()


class SettingsDialog(_ModalDialog):
    """Edit the most important parser and scanner settings."""

    def __init__(self, parent: tk.Misc, config: Config):
        super().__init__(parent, "Settings")
        self.config_obj = config
        parser = config.filename_parser
        scanner = config.scanner
        frame = ttk.Frame(self, style="Card.TFrame", padding=18)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="File name rules", style="Card.TLabel", font=("", 11, "bold")).grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(0, 6))
        ttk.Label(frame, style="CardMuted.TLabel", wraplength=600, justify="left",
                  text="Expected: <Applicant name>_<Application type>_<Job title>_<Company>.pdf  "
                       "Lists are comma separated.").grid(row=1, column=0, columnspan=2, sticky="w")
        self.vars: dict[str, tk.Variable] = {}
        fields = [
            ("expected_applicant_name", "Applicant name (empty = any)", parser.get("expected_applicant_name", "")),
            ("applicant_name_parts", "Name parts (if applicant name is empty)", str(parser.get("applicant_name_parts", 2))),
            ("application_types", "Application types", ", ".join(parser.get("application_types", []))),
            ("job_titles", "Job titles", ", ".join(parser.get("job_titles", []))),
            ("ignored_trailing_tokens", "Ignored version markers (regex)", ", ".join(parser.get("ignored_trailing_tokens", []))),
            ("min_file_age_seconds", "Ignore files modified in the last (seconds)", str(scanner.get("min_file_age_seconds", 3.0))),
        ]
        for row, (key, label, value) in enumerate(fields, start=2):
            ttk.Label(frame, text=label + ":", style="CardKey.TLabel").grid(row=row, column=0, sticky="w", pady=4, padx=(0, 12))
            var = tk.StringVar(value=value)
            ttk.Entry(frame, textvariable=var, width=52).grid(row=row, column=1, sticky="ew", pady=4)
            self.vars[key] = var
        row = len(fields) + 2
        self.vars["require_application_type"] = tk.BooleanVar(value=parser.get("require_application_type", True))
        self.vars["require_job_title"] = tk.BooleanVar(value=parser.get("require_job_title", True))
        ttk.Checkbutton(frame, text="Application type is required", style="Card.TCheckbutton",
                        variable=self.vars["require_application_type"]).grid(row=row, column=1, sticky="w")
        ttk.Checkbutton(frame, text="Job title is required (recommended)", style="Card.TCheckbutton",
                        variable=self.vars["require_job_title"]).grid(row=row + 1, column=1, sticky="w")
        ttk.Label(frame, style="CardMuted.TLabel", wraplength=600, justify="left",
                  text=f"Advanced settings: {config.paths.config_file}").grid(
            row=row + 2, column=0, columnspan=2, sticky="w", pady=(10, 0))
        buttons = ttk.Frame(frame, style="Card.TFrame")
        buttons.grid(row=row + 3, column=0, columnspan=2, sticky="e", pady=(14, 0))
        ttk.Button(buttons, text="Cancel", command=self.cancel).pack(side="right")
        ttk.Button(buttons, text="Save", style="Accent.TButton", command=self._save).pack(side="right", padx=(0, 8))
        frame.columnconfigure(1, weight=1)

    def _save(self) -> None:
        def as_list(key: str) -> list[str]:
            return [v.strip() for v in str(self.vars[key].get()).split(",") if v.strip()]

        try:
            parts = int(str(self.vars["applicant_name_parts"].get()).strip() or "2")
            min_age = float(str(self.vars["min_file_age_seconds"].get()).strip().replace(",", ".") or "3")
            if parts < 0 or min_age < 0:
                raise ValueError
        except ValueError:
            messagebox.showerror(APP_NAME, "Name parts and seconds must be positive numbers.", parent=self)
            return
        import re
        for pattern in as_list("ignored_trailing_tokens"):
            try:
                re.compile(pattern)
            except re.error as exc:
                messagebox.showerror(APP_NAME, f"Invalid version marker pattern '{pattern}': {exc}", parent=self)
                return
        parser = self.config_obj.filename_parser
        parser["expected_applicant_name"] = str(self.vars["expected_applicant_name"].get()).strip()
        parser["applicant_name_parts"] = parts
        parser["application_types"] = as_list("application_types")
        parser["job_titles"] = as_list("job_titles")
        parser["ignored_trailing_tokens"] = as_list("ignored_trailing_tokens")
        parser["require_application_type"] = bool(self.vars["require_application_type"].get())
        parser["require_job_title"] = bool(self.vars["require_job_title"].get())
        self.config_obj.scanner["min_file_age_seconds"] = min_age
        self.result = True
        self.destroy()


# --------------------------------------------------------------------------
# Main window
# --------------------------------------------------------------------------

GmailFactory = Callable[..., GmailClient]


class SentenceDialog(tk.Toplevel):
    """Job Finder company sentences: used or not, the sentence, its source and
    why it is not used - checked before the run.  show() -> True = start."""

    def __init__(self, parent: tk.Misc, companies: list):
        super().__init__(parent)
        from pflege_csv import satz_review
        self.title("Firmensätze prüfen")
        self.geometry("1250x620")
        self.transient(parent)
        self.result = False
        rows = [(c, satz_review(c)) for c in companies]
        used = sum(1 for _c, r in rows if r[0].startswith("ja"))
        ttk.Label(self, wraplength=1200, justify="left", text=(
            f"{used} von {len(rows)} Anschreiben bekommen den Firmensatz aus dem Job Finder (eigener Absatz nach dem "
            "ersten; in der E-Mail der Kurzsatz). Alle anderen bekommen den neutralen Brief. Bitte jeden Satz mit "
            "seiner Quelle vergleichen (Doppelklick kopiert die Quelle).")).pack(fill="x", padx=12, pady=(10, 6))
        frame = ttk.Frame(self)
        frame.pack(fill="both", expand=True, padx=12)
        cols = (("firma", "Firma", 200), ("used", "Verwendet", 80), ("satz", "Firmensatz", 340),
                ("kurz", "Kurzsatz (E-Mail)", 200), ("sicher", "Sicherheit", 70), ("fakt", "Fakt (Original)", 200),
                ("quelle", "Quelle", 160), ("grund", "Grund (nicht verwendet)", 200))
        self.tree = ttk.Treeview(frame, columns=[c[0] for c in cols], show="headings")
        for key, title, width in cols:
            self.tree.heading(key, text=title, anchor="w")
            self.tree.column(key, width=width, anchor="w")
        scroll = ttk.Scrollbar(frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.pack(side="left", fill="both", expand=True)
        scroll.pack(side="left", fill="y")
        for c, (used_, satz, kurz, quelle, sicher, fakt, why) in rows:
            self.tree.insert("", "end", values=(c.name, used_, satz, kurz, sicher, fakt, quelle,
                                                "" if used_.startswith("ja") else why))
        self.tree.bind("<Double-1>", self._copy_source)
        bar = ttk.Frame(self)
        bar.pack(fill="x", padx=12, pady=10)
        ttk.Button(bar, text="Abbrechen", command=self.destroy).pack(side="right")
        ttk.Button(bar, text="Weiter", style="Accent.TButton", command=self.accept).pack(side="right", padx=(0, 6))

    def _copy_source(self, _event=None) -> None:
        selected = self.tree.selection()
        if selected:
            self.clipboard_clear()
            self.clipboard_append(str(self.tree.set(selected[0], "quelle")))

    def accept(self) -> None:
        self.result = True
        self.destroy()

    def show(self) -> bool:
        self.grab_set()
        self.wait_window()
        return self.result


class SpecialtyDialog(tk.Toplevel):
    """Elektroniker: detected specialty per company, changeable before the
    run.  Returns {e-mail: specialty ("" = neutral)} or None (cancelled)."""

    NEUTRAL_LABEL = "neutral (Fachrichtung unklar)"

    def __init__(self, parent: tk.Misc, companies: list, fonts: dict):
        super().__init__(parent)
        from bereiche import ELEKTRO_FACH
        self.title("Elektroniker - Fachrichtung je Firma prüfen")
        self.geometry("1100x620")
        self.transient(parent)
        self.result: dict[str, str] | None = None
        self.values = {c.email: c.fach for c in companies}
        self.companies = companies
        ttk.Label(self, wraplength=1050, justify="left", text=(
            "Jede Firma bekommt ein Anschreiben für ihre Fachrichtung (Betreff, Text und E-Mail). Erkannt wird sie "
            "nur aus der Stellenanzeige; ist sie unklar oder sind es mehrere, wird das neutrale Anschreiben "
            "(\"Elektroniker\") verwendet. Zeilen markieren (Strg/Shift für mehrere), Fachrichtung wählen, "
            "\"Übernehmen\".")).pack(fill="x", padx=12, pady=(10, 6))
        frame = ttk.Frame(self)
        frame.pack(fill="both", expand=True, padx=12)
        cols = (("prio", "Prio", 45), ("firma", "Firma", 300), ("anzeige", "Stellenanzeige", 380),
                ("fach", "Fachrichtung (für das Anschreiben)", 300))
        self.tree = ttk.Treeview(frame, columns=[c[0] for c in cols], show="headings", selectmode="extended")
        for key, title, width in cols:
            self.tree.heading(key, text=title, anchor="w")
            self.tree.column(key, width=width, anchor="w")
        scroll = ttk.Scrollbar(frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.pack(side="left", fill="both", expand=True)
        scroll.pack(side="left", fill="y")
        for c in companies:
            self.tree.insert("", "end", iid=c.email, values=(c.priority, c.name, c.reason.replace("Stellenanzeige: ", ""),
                                                            self._label(c.fach)))
        bar = ttk.Frame(self)
        bar.pack(fill="x", padx=12, pady=10)
        self.choice = tk.StringVar(value=self.NEUTRAL_LABEL)
        ttk.Combobox(bar, textvariable=self.choice, state="readonly", width=40,
                     values=[self.NEUTRAL_LABEL] + list(ELEKTRO_FACH)).pack(side="left")
        ttk.Button(bar, text="Übernehmen (markierte Zeilen)", command=self.apply).pack(side="left", padx=(6, 0))
        self.summary = ttk.Label(bar)
        self.summary.pack(side="left", padx=(16, 0))
        ttk.Button(bar, text="Abbrechen", command=self.destroy).pack(side="right")
        ttk.Button(bar, text="Weiter", style="Accent.TButton", command=self.accept).pack(side="right", padx=(0, 6))
        self._update_summary()

    def _label(self, fach: str) -> str:
        return fach or self.NEUTRAL_LABEL

    def _update_summary(self) -> None:
        neutral = sum(1 for v in self.values.values() if not v)
        self.summary.configure(text=f"{len(self.values)} Firmen, davon {neutral} neutral")

    def apply(self) -> None:
        fach = "" if self.choice.get() == self.NEUTRAL_LABEL else self.choice.get()
        for email in self.tree.selection():
            self.values[email] = fach
            self.tree.set(email, "fach", self._label(fach))
        self._update_summary()

    def accept(self) -> None:
        self.result = dict(self.values)
        self.destroy()

    def show(self) -> dict[str, str] | None:
        self.grab_set()
        self.wait_window()
        return self.result


def _modal(method: Callable[..., Any]) -> Callable[..., Any]:
    """Marks a method that opens a dialog, so the automatic check waits."""
    import functools

    @functools.wraps(method)
    def wrapper(self: "App", *args: Any, **kwargs: Any) -> Any:
        self._modal_depth += 1
        try:
            return method(self, *args, **kwargs)
        finally:
            self._modal_depth -= 1
    return wrapper


class App(tk.Tk):
    POLL_MS = 50

    def __init__(
        self,
        config: Config,
        db: Database,
        *,
        token_store: TokenStore | None = None,
        gmail_factory: GmailFactory | None = None,
        force_dry_run: bool = False,
        auto_connect: bool = True,
    ):
        super().__init__()
        self.config_obj = config
        self.db = db
        self.paths = config.paths
        self.token_store = token_store or TokenStore(config.paths.token_file)
        self.gmail_factory: GmailFactory = gmail_factory or GmailClient.connect
        self.force_dry_run = force_dry_run
        self.worker = Worker()
        self.log_queue: "queue.Queue[str]" = queue.Queue()
        self._log_handler = QueueLogHandler(self.log_queue)
        logging.getLogger().addHandler(self._log_handler)

        # Workflow state
        self.gmail: GmailClient | None = None
        self.gmail_state = "disconnected"  # disconnected / connecting / connected / expired
        self.current_pdf: PdfFile | None = None
        self.parse_result: ParseResult | None = None
        self.company: str | None = None
        self.drafts: list[DraftInfo] | None = None
        self.drafts_truncated = False
        self.outcome: MatchOutcome | None = None
        self.selected_match: DraftMatch | None = None
        self.manual_match: DraftMatch | None = None
        self.rejected_draft_ids: set[str] = set()
        self.busy = False
        self.last_result: AttachResult | None = None
        self._tree_items: dict[str, DraftMatch] = {}
        self._history_items: dict[str, HistoryRecord] = {}
        # Automatic checking
        self._auto_flow = False          # current PDF was found by the automatic check
        self._auto_seen: set[str] = set()  # PDFs (SHA-256) already shown automatically
        self._auto_sender: AutoSender | None = None
        self._auto_running = False       # an automatic check is queued/running
        self._auto_last: AutoResult | None = None
        # Automatic mode reconnects Gmail by itself (network drop at startup,
        # after sleep, temporary sign-in problem) - no restart needed.
        self._reconnect_delay = self.RECONNECT_FIRST_SECONDS
        self._reconnect_at = time.monotonic() + self.RECONNECT_FIRST_SECONDS
        self._last_sent: AutoResult | None = None
        self._last_problem: AutoResult | None = None
        self._watch_text = ""
        self._modal_depth = 0            # >0 while a dialog is open
        # Bulk mode (tab "Bulk")
        self._bulk: BulkRunner | None = None
        self._bulk_active = False        # a bulk run exists (running or paused)
        self._bulk_state = "idle"        # idle / loading / running / paused / stopped / finished
        self._bulk_reason = ""
        self._bulk_next_at = 0.0
        self._bulk_in_flight = False
        self._bulk_started = 0.0
        self._bulk_sent_times: list[float] = []
        self._bulk_step_times: list[float] = []   # seconds per handled PDF (recent)
        self._bulk_step_start = 0.0

        self.title(f"{APP_NAME} {APP_VERSION}")
        self.geometry("1220x840")
        self.minsize(1000, 700)
        self.fonts = _setup_style(self)
        self.report_callback_exception = self._on_tk_exception  # type: ignore[assignment]
        self.protocol("WM_DELETE_WINDOW", self._on_close)

        self.dry_run_var = tk.BooleanVar(value=True if force_dry_run else config.dry_run)
        self.show_dry_runs_var = tk.BooleanVar(value=True)
        self.folder_var = tk.StringVar(value=str(config.watch_folder))
        self.auto_check_var = tk.BooleanVar(value=config.auto_check)
        self.auto_send_var = tk.BooleanVar(value=config.auto_send)

        self._build_menu()
        self._build_header()
        self._build_statusbar()  # packed before the body so it is never squeezed out
        self._build_body()
        self._reset_workflow(keep_status=True)
        self._update_dry_run_ui()
        self.refresh_history()
        self.after(self.POLL_MS, self._poll)
        self.after(1000, self._auto_tick)

        incomplete = self.db.list_incomplete()
        if incomplete:
            self._set_status(f"{len(incomplete)} earlier operation(s) need to be checked - "
                             "they are verified automatically when Gmail is connected.")
        if auto_connect and self.token_store.exists():
            self.after(200, lambda: self.connect_gmail(interactive=False))

    # ------------------------------------------------------------------
    # Construction
    # ------------------------------------------------------------------
    def _build_menu(self) -> None:
        menubar = tk.Menu(self)
        file_menu = tk.Menu(menubar, tearoff=False)
        file_menu.add_command(label="Select Bewerbungen folder...", command=self.browse_folder)
        file_menu.add_command(label="Select OAuth credentials file...", command=self.select_credentials_file)
        file_menu.add_command(label="Settings...", command=self.open_settings)
        file_menu.add_separator()
        file_menu.add_command(label="Open data folder", command=lambda: open_in_file_manager(self.paths.root))
        file_menu.add_command(label="Open log folder", command=lambda: open_in_file_manager(self.paths.log_dir))
        file_menu.add_separator()
        file_menu.add_command(label="Exit", command=self._on_close)
        menubar.add_cascade(label="File", menu=file_menu)
        gmail_menu = tk.Menu(menubar, tearoff=False)
        gmail_menu.add_command(label="Connect Gmail", command=lambda: self.connect_gmail(interactive=True))
        gmail_menu.add_command(label="Check Gmail for bounces ...", command=self._scan_bounces)
        gmail_menu.add_command(label="Disconnect and remove token", command=self.disconnect_gmail)
        menubar.add_cascade(label="Gmail", menu=gmail_menu)
        help_menu = tk.Menu(menubar, tearoff=False)
        help_menu.add_command(label="How it works", command=self._show_help)
        help_menu.add_command(label="Update the app ...", command=self._update_app)
        help_menu.add_command(label="About", command=self._show_about)
        menubar.add_cascade(label="Help", menu=help_menu)
        self.configure(menu=menubar)

    def _build_header(self) -> None:
        """Navy sidebar: name, the four pages, Gmail and mode at the bottom."""
        side = ttk.Frame(self, style="Side.TFrame", width=236)
        side.pack(side="left", fill="y")
        side.pack_propagate(False)
        brand = ttk.Frame(side, style="Side.TFrame", padding=(20, 22, 20, 18))
        brand.pack(fill="x")
        mark = ttk.Frame(brand, style="SideAmber.TFrame", width=10, height=26)
        mark.pack(side="left", padx=(0, 10))
        mark.pack_propagate(False)
        names = ttk.Frame(brand, style="Side.TFrame")
        names.pack(side="left")
        ttk.Label(names, text="Bewerbung", style="SideBrand.TLabel").pack(anchor="w")
        ttk.Label(names, text="letter · PDF · e-mail", style="SideMuted.TLabel").pack(anchor="w")
        self._nav_frame = ttk.Frame(side, style="Side.TFrame", padding=(10, 6))
        self._nav_frame.pack(fill="x")
        bottom = ttk.Frame(side, style="Side.TFrame", padding=(18, 12, 18, 18))
        bottom.pack(side="bottom", fill="x")
        self.gmail_pill = ttk.Label(bottom, text="● Gmail: not connected", style="PillOff.TLabel")
        self.gmail_pill.pack(fill="x")
        self.mode_pill = ttk.Label(bottom, text="", style="PillDry.TLabel")
        self.mode_pill.pack(fill="x", pady=(8, 0))
        ttk.Label(bottom, text=f"{APP_NAME} {APP_VERSION}", style="SideMuted.TLabel").pack(anchor="w", pady=(12, 0))

    PAGES = (("start_tab", "Apply", "Company list in → one application per company: letter, PDF, e-mail."),
             ("bereiche_tab", "Bereiche", "Letter text, base PDF and signature for each job you apply for."),
             ("history_tab", "History", "Everything that was attached or sent."),
             ("more_tab", "More", "Single PDF → draft, a folder of PDFs, run details and the activity log."))

    def _build_nav(self) -> None:
        self._nav_buttons = {}
        for attr, title, _sub in self.PAGES:
            frame = getattr(self, attr)
            button = ttk.Button(self._nav_frame, text=title, style="Nav.TButton",
                                command=lambda f=frame: self.show_tab(f))
            button.pack(fill="x", pady=1)
            self._nav_buttons[str(frame)] = button
        self.notebook.bind("<<NotebookTabChanged>>", lambda _e: self._nav_sync(), add="+")
        self._nav_sync()

    def _nav_sync(self) -> None:
        current = self.notebook.select()
        for key, button in self._nav_buttons.items():
            button.configure(style="NavOn.TButton" if key == current else "Nav.TButton")
        for attr, title, sub in self.PAGES:
            if str(getattr(self, attr)) == current:
                self.page_title.configure(text=title)
                self.page_sub.configure(text=sub)

    def show_tab(self, frame: ttk.Frame) -> None:
        """Bring any tab to the front (also the ones under "More")."""
        if frame in (self.attach_tab, self.bulk_tab, self.log_tab):
            self.notebook.select(self.more_tab)
            self.more_notebook.select(frame)
        else:
            self.notebook.select(frame)

    def _card(self, parent: tk.Misc, title: str) -> ttk.Frame:
        """White card with a 1px border and its title inside."""
        card = ttk.Frame(parent, style="CardBox.TFrame", padding=(16, 40, 16, 14))
        label = ttk.Label(card, text=title, style="CardTitle.TLabel")
        label.place(x=-1, y=-29)          # coordinates start inside the padding
        card.after_idle(label.lift)
        return card

    def _build_body(self) -> None:
        # Four main tabs; the older single-PDF / PDF-folder tools and the log
        # are under "More".
        head = ttk.Frame(self, padding=(26, 20, 26, 4))
        head.pack(fill="x")
        self.page_title = ttk.Label(head, style="PageTitle.TLabel")
        self.page_title.pack(anchor="w")
        self.page_sub = ttk.Label(head, style="PageSub.TLabel")
        self.page_sub.pack(anchor="w", pady=(2, 0))
        self.notebook = ttk.Notebook(self, style="Side.TNotebook")
        self.notebook.pack(fill="both", expand=True, padx=20, pady=(4, 0))
        self.start_tab = ttk.Frame(self.notebook, padding=(4, 10, 4, 4))
        self.bereiche_tab = ttk.Frame(self.notebook, padding=(4, 10, 4, 4))
        self.history_tab = ttk.Frame(self.notebook, padding=(4, 10, 4, 4))
        self.more_tab = ttk.Frame(self.notebook, padding=(4, 6, 4, 4))
        self.notebook.add(self.start_tab, text="  ▶ Apply  ")
        self.notebook.add(self.bereiche_tab, text="  Bereiche (letters & files)  ")
        self.notebook.add(self.history_tab, text="  History  ")
        self.notebook.add(self.more_tab, text="  More  ")
        self.more_notebook = ttk.Notebook(self.more_tab)
        self.more_notebook.pack(fill="both", expand=True)
        self.attach_tab = ttk.Frame(self.more_notebook, padding=(4, 10, 4, 4))
        self.bulk_tab = ttk.Frame(self.more_notebook, padding=(4, 10, 4, 4))
        self.log_tab = ttk.Frame(self.more_notebook, padding=(4, 10, 4, 4))
        self.more_notebook.add(self.attach_tab, text="Single PDF → draft")
        self.more_notebook.add(self.bulk_tab, text="Run details / folder of PDFs")
        self.more_notebook.add(self.log_tab, text="Activity log")
        self._build_attach_tab(self.attach_tab)
        self._build_history_tab(self.history_tab)
        self._build_log_tab(self.log_tab)
        self.bereiche = BereichStore(self.paths.root)
        self._build_bulk_tab(self.bulk_tab)
        self._build_bereiche_tab(self.bereiche_tab)
        self._build_start_tab(self.start_tab)
        self.notebook.select(self.start_tab)
        self._build_nav()
        self._polish_tk_widgets(self)
        self.after(1500, self._bereiche_auto_import)

    def _polish_tk_widgets(self, widget: tk.Misc) -> None:
        """Plain Tk text boxes and lists get the same soft look as the rest."""
        c = COLORS
        for child in widget.winfo_children():
            try:
                if isinstance(child, (tk.Text, tk.Listbox)):
                    child.configure(relief="flat", borderwidth=0, highlightthickness=1,
                                    highlightbackground=c["border"], highlightcolor=c["accent"],
                                    selectbackground="#e3e9fb", selectforeground=c["text"])
                    if isinstance(child, tk.Text):
                        child.configure(padx=10, pady=8)
                    else:
                        child.configure(activestyle="none")
            except tk.TclError:
                pass
            self._polish_tk_widgets(child)

    # ------------------------------------------------------------------
    # Bulk mode: thousands of PDFs, one by one
    # ------------------------------------------------------------------
    def _build_bulk_tab(self, tab: ttk.Frame) -> None:
        tab.columnconfigure(0, weight=1)
        tab.rowconfigure(2, weight=1)
        control = self._card(tab, "Bulk: every PDF of the folder into its own draft, one by one")
        control.grid(row=0, column=0, sticky="ew")
        ttk.Label(control, style="Card.TLabel", wraplength=1100, justify="left", text=(
            "Goes through ALL PDFs of the Bewerbungen folder that were not sent yet (oldest first). Each PDF "
            "goes only into the draft that clearly belongs to its company (subject, recipient or "
            "'bei <Firma> bewerben'), is attached and sent. PDFs without a clear draft are skipped and "
            "listed - they never stop the run. Stop and Pause take effect after the current e-mail.")).grid(
            row=0, column=0, columnspan=8, sticky="w", pady=(0, 8))
        self.bulk_start = ttk.Button(control, text="▶ Start", style="Accent.TButton", command=self.bulk_start_run)
        self.bulk_pause = ttk.Button(control, text="⏸ Pause", command=self.bulk_toggle_pause)
        self.bulk_stop = ttk.Button(control, text="■ Stop", style="Danger.TButton", command=self.bulk_stop_run)
        self.bulk_retry = ttk.Button(control, text="↻ Retry skipped", command=self.bulk_retry_skipped)
        self.bulk_report = ttk.Button(control, text="Save report (CSV)", command=self.bulk_save_report)
        for col, button in enumerate((self.bulk_start, self.bulk_pause, self.bulk_stop, self.bulk_retry,
                                      self.bulk_report)):
            button.grid(row=1, column=col, sticky="w", padx=(0, 6))
        source = ttk.Frame(control, style="Card.TFrame")
        source.grid(row=3, column=0, columnspan=6, sticky="w", pady=(8, 0))
        self.bulk_source_var = tk.StringVar(value="folder")
        ttk.Radiobutton(source, text="PDFs in the folder", value="folder", variable=self.bulk_source_var,
                        style="Card.TRadiobutton").pack(side="left")
        ttk.Radiobutton(source, text="Company list (CSV): Anschreiben + PDF, draft, attach, send",
                        value="csv", variable=self.bulk_source_var, style="Card.TRadiobutton").pack(side="left", padx=(14, 0))
        csv_row = ttk.Frame(control, style="Card.TFrame")
        csv_row.grid(row=4, column=0, columnspan=6, sticky="w", pady=(4, 0))
        self.bulk_csv_var = tk.StringVar(value=self.config_obj.data.get("pflege_csv", ""))
        ttk.Label(csv_row, text="Bereich:", style="Card.TLabel").pack(side="left")
        self.bulk_bereich_var = tk.StringVar(value=self.config_obj.data.get("bulk_bereich", "Pflegefachmann"))
        self.bulk_bereich_box = ttk.Combobox(csv_row, textvariable=self.bulk_bereich_var, state="readonly", width=20,
                                             values=[b.name for b in self.bereiche.all()])
        self.bulk_bereich_box.pack(side="left", padx=(4, 12))
        self.bulk_bereich_box.bind("<<ComboboxSelected>>", lambda _e: self._bereich_changed())
        remembered = self._list_for(self._bulk_bereich())
        if remembered:
            self.bulk_csv_var.set(remembered)
        ttk.Button(csv_row, text="Company list (CSV)...",
                   command=lambda: self._bulk_pick(self.bulk_csv_var, "CSV", "*.csv")).pack(side="left")
        ttk.Label(csv_row, textvariable=self.bulk_csv_var, style="Card.TLabel", width=46).pack(side="left", padx=(6, 10))
        self.bulk_curate_button = ttk.Button(csv_row, text="Curate list (Excel)", command=self.bulk_curate)
        self.bulk_curate_button.pack(side="left")
        self.bulk_prio_vars = {p: tk.BooleanVar(value=True) for p in PRIORITIES}
        ttk.Label(source, text="   Priorities (A ad, B trains, C fitting company, D other):",
                  style="Card.TLabel").pack(side="left")
        for prio in PRIORITIES:
            ttk.Checkbutton(source, text=prio, variable=self.bulk_prio_vars[prio],
                            style="Card.TCheckbutton").pack(side="left", padx=(4, 0))
        self.bulk_delay_var = tk.IntVar(value=int(self.config_obj.data.get("bulk_delay_seconds", 20)))
        self.bulk_limit_var = tk.IntVar(value=int(self.config_obj.data.get("bulk_daily_limit", 400)))
        settings = ttk.Frame(control, style="Card.TFrame")
        settings.grid(row=2, column=0, columnspan=6, sticky="w", pady=(8, 0))
        ttk.Label(settings, text="Pause between e-mails (s):", style="Card.TLabel").pack(side="left")
        ttk.Spinbox(settings, from_=0, to=600, width=5, textvariable=self.bulk_delay_var,
                    command=self._bulk_save_settings).pack(side="left", padx=(4, 14))
        ttk.Label(settings, text="Max. e-mails per 24 h:", style="Card.TLabel").pack(side="left")
        ttk.Spinbox(settings, from_=1, to=2000, width=6, textvariable=self.bulk_limit_var,
                    command=self._bulk_save_settings).pack(side="left", padx=(4, 0))

        progress = self._card(tab, "Progress")
        progress.grid(row=1, column=0, sticky="ew", pady=(10, 0))
        progress.columnconfigure(0, weight=1)
        self.bulk_big = ttk.Label(progress, style="Card.TLabel", font=self.fonts["title"] if "title" in self.fonts
                                  else None, text="Not started.")
        self.bulk_big.grid(row=0, column=0, sticky="w")
        self.bulk_bar = ttk.Progressbar(progress, mode="determinate", maximum=1)
        self.bulk_bar.grid(row=1, column=0, sticky="ew", pady=(6, 6))
        self.bulk_counts = ttk.Label(progress, style="Card.TLabel")
        self.bulk_counts.grid(row=2, column=0, sticky="w")
        self.bulk_state_label = ttk.Label(progress, style="Card.TLabel", font=self.fonts.get("bold"))
        self.bulk_state_label.grid(row=3, column=0, sticky="w", pady=(4, 0))
        self.bulk_now = ttk.Label(progress, style="Card.TLabel")
        self.bulk_now.grid(row=4, column=0, sticky="w")
        self.bulk_speed = ttk.Label(progress, style="Card.TLabel", foreground=COLORS["muted"])
        self.bulk_speed.grid(row=5, column=0, sticky="w")

        table_card = self._card(tab, "Results (newest first)")
        table_card.grid(row=2, column=0, sticky="nsew", pady=(10, 0))
        table_card.columnconfigure(0, weight=1)
        table_card.rowconfigure(0, weight=1)
        cols = (("time", "Time", 70), ("pdf", "PDF", 330), ("company", "Company", 150),
                ("state", "Result", 120), ("detail", "Details", 520))
        self.bulk_tree = ttk.Treeview(table_card, columns=[c[0] for c in cols], show="headings", height=8)
        for key, title, width in cols:
            self.bulk_tree.heading(key, text=title, anchor="w")
            self.bulk_tree.column(key, width=width, anchor="w", stretch=key == "detail")
        self.bulk_tree.tag_configure("sent", foreground="#166534")
        self.bulk_tree.tag_configure("skipped", foreground="#9a3412")
        scroll = ttk.Scrollbar(table_card, orient="vertical", command=self.bulk_tree.yview)
        self.bulk_tree.configure(yscrollcommand=scroll.set)
        self.bulk_tree.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")
        self._bulk_refresh()

    # ------------------------------------------------------------------
    # Start page: the whole workflow in four steps, top to bottom
    # ------------------------------------------------------------------
    def _build_start_tab(self, tab: ttk.Frame) -> None:
        """Apply: everything on one page - steps on the left, progress and
        results on the right."""
        tab.columnconfigure(0, weight=5, uniform="apply")
        tab.columnconfigure(1, weight=6, uniform="apply")
        tab.rowconfigure(1, weight=1)
        self.start_next = ttk.Label(tab, style="Next.TLabel")
        self.start_next.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 8))
        left = ttk.Frame(tab)
        left.grid(row=1, column=0, sticky="nsew", padx=(0, 10))
        left.columnconfigure(0, weight=1)
        right = ttk.Frame(tab)
        right.grid(row=1, column=1, sticky="nsew")
        right.columnconfigure(0, weight=1)
        right.rowconfigure(2, weight=1)

        # 1 Gmail
        gmail = self._card(left, "1   Gmail")
        gmail.grid(row=0, column=0, sticky="ew")
        self.start_gmail = ttk.Label(gmail, style="Card.TLabel")
        self.start_gmail.pack(side="left")
        self.start_gmail_button = ttk.Button(gmail, text="Connect Gmail", command=lambda: self.connect_gmail(True))
        self.start_gmail_button.pack(side="right")

        # 2 list -> analysed at once, Bereich chosen from the file name
        lst = self._card(left, "2   Company list (CSV from the finder app)")
        lst.grid(row=1, column=0, sticky="ew", pady=(8, 0))
        lst.columnconfigure(1, weight=1)
        ttk.Button(lst, text="Choose list...", command=self._start_choose_list).grid(row=0, column=0, sticky="w")
        self.start_list_name = ttk.Label(lst, style="Card.TLabel", font=self.fonts.get("bold"))
        self.start_list_name.grid(row=0, column=1, sticky="w", padx=(8, 0))
        self.start_analysis = ttk.Label(lst, style="Card.TLabel", wraplength=440, justify="left")
        self.start_analysis.grid(row=1, column=0, columnspan=2, sticky="w", pady=(6, 0))
        ttk.Button(lst, text="Excel overview (+ Gmail check)", command=self.bulk_curate).grid(
            row=2, column=0, columnspan=2, sticky="w", pady=(6, 0))

        # 3 Beruf
        beruf = self._card(left, "3   Apply as")
        beruf.grid(row=2, column=0, sticky="ew", pady=(8, 0))
        self.start_bereich_box = ttk.Combobox(beruf, textvariable=self.bulk_bereich_var, state="readonly", width=24,
                                              values=[b.name for b in self.bereiche.all()])
        self.start_bereich_box.grid(row=0, column=0, sticky="w")
        self.start_bereich_box.bind("<<ComboboxSelected>>", lambda _e: self._bereich_changed())
        self.start_bereich_state = ttk.Label(beruf, style="Card.TLabel", wraplength=540, justify="left")
        self.start_bereich_state.grid(row=1, column=0, columnspan=3, sticky="w", pady=(6, 0))
        ttk.Button(beruf, text="Set up / preview", command=lambda: self._start_setup(None)).grid(
            row=0, column=2, sticky="e", padx=(8, 0))
        beruf.columnconfigure(1, weight=1)
        # kept for compatibility (tests / older code): one row per Bereich
        self.start_bereich_frame = ttk.Frame(beruf, style="Card.TFrame")

        # 4 options
        options = self._card(left, "4   Options")
        options.grid(row=3, column=0, sticky="ew", pady=(8, 0))
        row = ttk.Frame(options, style="Card.TFrame")
        row.pack(fill="x")
        ttk.Label(row, text="Send to:", style="Card.TLabel").pack(side="left")
        for prio, text in (("A", "A job ad"), ("B", "B trains"), ("C", "C fitting company"), ("D", "D other")):
            ttk.Checkbutton(row, text=text, variable=self.bulk_prio_vars[prio], style="Card.TCheckbutton",
                            command=self._start_list_changed).pack(side="left", padx=(6, 0))
        row2 = ttk.Frame(options, style="Card.TFrame")
        row2.pack(fill="x", pady=(6, 0))
        ttk.Label(row2, text="Pause between e-mails (s):", style="Card.TLabel").pack(side="left")
        ttk.Spinbox(row2, from_=0, to=600, width=5, textvariable=self.bulk_delay_var,
                    command=self._bulk_save_settings).pack(side="left", padx=(4, 14))
        ttk.Label(row2, text="Max. per day:", style="Card.TLabel").pack(side="left")
        ttk.Spinbox(row2, from_=1, to=2000, width=6, textvariable=self.bulk_limit_var,
                    command=self._bulk_save_settings).pack(side="left", padx=(4, 0))
        self.one_per_org_var = tk.BooleanVar(value=True)      # always: one application per organisation
        ttk.Label(options, text="One application per organisation (same e-mail domain or same name) - always.",
                  style="Card.TLabel").pack(anchor="w", pady=(6, 0))

        # 5 go
        go = self._card(right, "5   Go")
        go.grid(row=0, column=0, sticky="ew")
        self.start_really = tk.BooleanVar(value=not self.dry_run_active)
        ttk.Checkbutton(go, text="Really send e-mails   (off = test run: PDFs are built, nothing is sent)",
                        variable=self.start_really, style="Card.TCheckbutton",
                        command=self._start_really_toggled).pack(anchor="w")
        buttons = ttk.Frame(go, style="Card.TFrame")
        buttons.pack(fill="x", pady=(8, 0))
        self.start_go = ttk.Button(buttons, style="Accent.TButton", command=self._start_go)
        self.start_go.pack(side="left")
        self.start_pause = ttk.Button(buttons, text="⏸ Pause", command=self.bulk_toggle_pause)
        self.start_pause.pack(side="left", padx=(8, 0))
        ttk.Button(buttons, text="■ Stop", style="Danger.TButton", command=self.bulk_stop_run).pack(side="left", padx=(8, 0))

        # right: progress + results
        progress = self._card(right, "Progress")
        progress.grid(row=1, column=0, sticky="ew", pady=(8, 0))
        progress.columnconfigure(0, weight=1)
        self.start_progress = ttk.Label(progress, style="Card.TLabel", font=self.fonts["section"], text="Not started.")
        self.start_progress.grid(row=0, column=0, sticky="w")
        self.start_bar = ttk.Progressbar(progress, mode="determinate", maximum=1)
        self.start_bar.grid(row=1, column=0, sticky="ew", pady=(6, 4))
        self.start_counts = ttk.Label(progress, style="Card.TLabel", wraplength=560, justify="left")
        self.start_counts.grid(row=2, column=0, sticky="w")
        self.start_state = ttk.Label(progress, style="Card.TLabel", font=self.fonts.get("bold"), wraplength=560,
                                     justify="left")
        self.start_state.grid(row=3, column=0, sticky="w", pady=(4, 0))
        self.start_speed = ttk.Label(progress, style="Card.TLabel", foreground=COLORS["muted"], wraplength=560, justify="left")
        self.start_speed.grid(row=4, column=0, sticky="w")
        results = self._card(right, "Results (newest first)")
        results.grid(row=2, column=0, sticky="nsew", pady=(8, 0))
        results.columnconfigure(0, weight=1)
        results.rowconfigure(0, weight=1)
        cols = (("time", "Time", 60), ("company", "Company", 210), ("state", "Result", 110), ("detail", "Details", 260))
        self.start_tree = ttk.Treeview(results, columns=[c[0] for c in cols], show="headings")
        for key, title, width in cols:
            self.start_tree.heading(key, text=title, anchor="w")
            self.start_tree.column(key, width=width, anchor="w", stretch=key == "detail")
        self.start_tree.tag_configure("sent", foreground="#166534")
        self.start_tree.tag_configure("skipped", foreground="#9a3412")
        scroll = ttk.Scrollbar(results, orient="vertical", command=self.start_tree.yview)
        self.start_tree.configure(yscrollcommand=scroll.set)
        self.start_tree.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")
        ttk.Button(results, text="Save report (CSV)", command=self.bulk_save_report).grid(
            row=1, column=0, sticky="w", pady=(6, 0))

        self._start_analysis_text = ""
        self._start_list_changed()
        self.after(1500, self._start_tick)

    def _start_tick(self) -> None:
        try:
            if self.notebook.select() == str(self.start_tab):
                self._start_refresh()
        finally:
            self.after(1500, self._start_tick)

    def _start_choose_list(self) -> None:
        current = Path(self.bulk_csv_var.get() or "")
        name = filedialog.askopenfilename(parent=self, filetypes=[("CSV", "*.csv"), ("All files", "*.*")],
                                          initialdir=str(current.parent) if current.is_file() else None)
        if name:
            guess = self._bereich_from_name(Path(name).name)
            if guess is not None:
                self.bulk_bereich_var.set(guess.name)
            self.bulk_csv_var.set(name)
            self._remember_list(name)
            self._start_list_changed()

    def _list_for(self, bereich) -> str:
        """The list last used for this Bereich ('' if none or gone)."""
        if bereich is None:
            return ""
        saved = self.config_obj.data.get("bereich_lists", {}).get(bereich.key, "")
        return saved if saved and Path(saved).is_file() else ""

    def _remember_list(self, path: str) -> None:
        bereich = self._bulk_bereich()
        self.config_obj.data["pflege_csv"] = path
        if bereich is not None and path:
            lists = dict(self.config_obj.data.get("bereich_lists", {}))
            lists[bereich.key] = path
            self.config_obj.data["bereich_lists"] = lists
        self._save_config()

    def _bereich_changed(self) -> None:
        """Another Bereich chosen: load the list last used for it."""
        self.bulk_csv_var.set(self._list_for(self._bulk_bereich()))
        self._save_config()
        self._start_list_changed()

    def _bereich_from_name(self, filename: str):
        return guess_bereich(self.bereiche.all(), filename)

    def _start_list_changed(self) -> None:
        """Analyse the chosen list at once (no Gmail): how many applications."""
        path = Path(self.bulk_csv_var.get() or "-")
        bereich = self._bulk_bereich()
        self.start_list_name.configure(text=path.name if path.is_file() else (
            f"no list for {bereich.name} yet" if bereich is not None else "no list chosen yet"))
        if not path.is_file() or bereich is None:
            self._start_analysis_text = ""
            self._start_refresh()
            return
        sent = self.bereiche.sent_list()
        priorities = {p for p, var in self.bulk_prio_vars.items() if var.get()}
        one_per_org = bool(self.one_per_org_var.get())

        def task():
            rows = read_csv(path)
            return rows, curate(rows, sent, bereich=bereich, one_per_org=one_per_org)

        def done(future) -> None:
            if future.exception() is not None:
                self._start_analysis_text = f"✖ Could not read the list: {future.exception()}"
            else:
                rows, cur = future.result()
                chosen = [c for c in cur.companies if c.priority in priorities]
                counts = {p: sum(1 for c in chosen if c.priority == p) for p in PRIORITIES}
                reasons: dict[str, int] = {}
                for reason in cur.row_reasons.values():
                    reasons[reason.split(" (")[0]] = reasons.get(reason.split(" (")[0], 0) + 1
                with_mail = len(rows) - reasons.get("ohne E-Mail", 0)
                text = (f"{self._n(len(rows))} companies, {self._n(with_mail)} with e-mail  →  "
                        f"{self._n(len(chosen))} applications  (A {counts['A']} · B {counts['B']} · C {counts['C']} "
                        f"· D {counts['D']})")
                left = [f"{n} {k}" for k, n in reasons.items() if k != "ohne E-Mail"]
                if left:
                    text += "\nNot included: " + ", ".join(left)
                if bereich.specialty_mode == "elektro":
                    known = sum(1 for c in chosen if c.fach)
                    text += f"\nSpecialty recognised for {known}, neutral letter for {len(chosen) - known} - you can change it before the start."
                guess = self._bereich_from_name(path.name)
                if guess is not None and guess.key != bereich.key:
                    text = f"⚠ This looks like a {guess.name} list, but 'Apply as' is {bereich.name}.\n" + text
                self._start_analysis_text = text
            self._start_refresh()

        self._start_analysis_text = "Reading the list ..."
        self.worker.submit(task, done)
        self._start_refresh()

    def _start_really_toggled(self) -> None:
        really = bool(self.start_really.get())
        if really and not self.ask_yes_no(
                "Really send the applications?\n\nEvery company of the list gets an e-mail with its PDF. "
                "Sent e-mails cannot be recalled.", title="Really send", warning=True):
            self.start_really.set(False)
            return
        self.dry_run_var.set(not really)
        self._on_dry_run_toggled()
        self.start_really.set(not self.dry_run_active)
        self._start_refresh()

    def _start_problems(self) -> list[tuple[str, str]]:
        """What still blocks a run: (text, step)."""
        problems = []
        if self.gmail is None:
            problems.append(("Connect Gmail (step 1).", "gmail"))
        if not Path(self.bulk_csv_var.get() or "-").is_file():
            problems.append(("Choose the company list (step 2).", "list"))
        b = self._bulk_bereich()
        if b is None:
            problems.append(("Choose what you apply as (step 3).", "bereich"))
        elif not b.ready:
            problems.append((f"Set up '{b.name}': click 'Set up / preview' (step 3).", "bereich"))
        if not any(var.get() for var in self.bulk_prio_vars.values()):
            problems.append(("Tick at least one of A-D (step 4).", "options"))
        return problems

    def _start_refresh(self) -> None:
        self.start_gmail.configure(text=(f"✔ Connected: {self.gmail.account_email}" if self.gmail is not None
                                         else "✖ Not connected"))
        self.start_gmail_button.configure(text="Reconnect" if self.gmail is not None else "Connect Gmail")
        self.start_bereich_box.configure(values=[b.name for b in self.bereiche.all()])
        b = self._bulk_bereich()
        if b is None:
            state = "choose one"
        elif b.ready:
            state = "✔ ready"
        else:
            missing = [k for k, v in b.status().items() if is_missing(v)]
            state = "✖ not set up: " + ", ".join({"basis": "base PDF", "unterschrift": "signature",
                                                  "text": "letter text", "update": "Elektroniker update"}.get(k, k)
                                                 for k in missing)
        self.start_bereich_state.configure(text=state)
        for child in self.start_bereich_frame.winfo_children():
            child.destroy()
        for item in self.bereiche.all():               # (hidden) per-Bereich rows, used by tests
            row = ttk.Frame(self.start_bereich_frame, style="Card.TFrame")
            row.pack()
            missing = [k for k, v in item.status().items() if is_missing(v)]
            ttk.Label(row, text="✔ ready" if item.ready else "✖ not set up: " + ", ".join(
                {"update": "Elektroniker update"}.get(k, k) for k in missing)).pack()
        self.start_analysis.configure(text=self._start_analysis_text or "Choose the CSV list made by the finder app.")
        problems = self._start_problems()
        running = self._bulk_state in ("loading", "running", "paused")
        if running:
            self.start_next.configure(text="Running - pause or stop in step 5. Results appear below it.")
        elif problems:
            self.start_next.configure(text="Next: " + problems[0][0])
        else:
            self.start_next.configure(text="Ready. Click the big button in step 5 (top right).")
        label = "✉ Start sending" if not self.dry_run_active else "▶ Start test run (nothing is sent)"
        self.start_go.configure(text=label)
        self.start_go.state(["disabled"] if problems or running else ["!disabled"])
        self.start_pause.configure(text="▶ Continue" if self._bulk_state == "paused" else "⏸ Pause")

    def _start_setup(self, key: str | None) -> None:
        b = self._bulk_bereich()
        self.show_tab(self.bereiche_tab)
        self._bereich_refresh_list(key or (b.key if b else None))

    def _start_go(self) -> None:
        if self._start_problems():
            self._start_refresh()
            return
        if not self._list_fits(Path(self.bulk_csv_var.get()), self._bulk_bereich()):
            return
        self.bulk_source_var.set("csv")
        self.start_tree.delete(*self.start_tree.get_children())
        self.bulk_start_run()
        self._start_refresh()

    def _bulk_bereich(self):
        name = self.bulk_bereich_var.get()
        self.config_obj.data["bulk_bereich"] = name
        return next((b for b in self.bereiche.all() if b.name == name), None)

    # ------------------------------------------------------------------
    # Bereiche: one base PDF, signature and letter per Bereich
    # ------------------------------------------------------------------
    def _build_bereiche_tab(self, tab: ttk.Frame) -> None:
        tab.columnconfigure(1, weight=1)
        tab.rowconfigure(0, weight=1)
        left = self._card(tab, "Bereiche")
        left.grid(row=0, column=0, sticky="nsw", padx=(0, 10))
        self.bereich_list = tk.Listbox(left, height=12, width=24, exportselection=False, activestyle="none")
        self.bereich_list.pack(fill="y", expand=True)
        self.bereich_list.bind("<<ListboxSelect>>", lambda _e: self._bereich_show())
        ttk.Button(left, text="+ New Bereich", command=self._bereich_new).pack(fill="x", pady=(8, 0))
        ttk.Button(left, text="Find my files automatically", command=self._bereiche_auto_import).pack(fill="x", pady=(4, 0))
        right = self._card(tab, "Selected Bereich")
        right.grid(row=0, column=1, sticky="nsew")
        right.columnconfigure(1, weight=1)
        self.bereich_status = ttk.Label(right, style="Card.TLabel", font=self.fonts.get("bold"), wraplength=620,
                                        justify="left")
        self.bereich_status.grid(row=0, column=0, columnspan=4, sticky="w", pady=(0, 8))
        files = ttk.Frame(right, style="Card.TFrame")
        files.grid(row=1, column=0, columnspan=4, sticky="w")
        ttk.Button(files, text="Base PDF (whole application WITHOUT Anschreiben)...",
                   command=lambda: self._bereich_file("basis")).pack(side="left")
        ttk.Button(files, text="Signature (PNG/JPG)...",
                   command=lambda: self._bereich_file("unterschrift")).pack(side="left", padx=(6, 0))
        ttk.Button(files, text="Add pages to the end...",
                   command=self._bereich_add_pages).pack(side="left", padx=(6, 0))
        ttk.Label(files, text="   Anschreiben on page:", style="Card.TLabel").pack(side="left")
        self.bereich_position = tk.IntVar(value=1)
        ttk.Spinbox(files, from_=1, to=30, width=4, textvariable=self.bereich_position).pack(side="left", padx=(4, 0))
        self.bereich_fields: dict[str, tk.StringVar] = {}
        for row, (key, label) in enumerate((("name", "Name in the app"), ("titel", "Job title (subject + e-mail)"),
                                            ("subject", "Subject in the letter"), ("file_word", "Word in the PDF name")), 2):
            ttk.Label(right, text=label + ":", style="Card.TLabel").grid(row=row, column=0, sticky="w", pady=2)
            var = tk.StringVar()
            ttk.Entry(right, textvariable=var).grid(row=row, column=1, columnspan=3, sticky="ew", pady=2)
            self.bereich_fields[key] = var
        ttk.Label(right, text="Anschreiben (after the salutation; empty line = new paragraph; "
                              "{fach} {firma} {ort} are filled in):", style="Card.TLabel").grid(
            row=6, column=0, columnspan=4, sticky="w", pady=(8, 2))
        self.bereich_text = tk.Text(right, height=14, wrap="word", font=self.fonts["small"], relief="solid", borderwidth=1)
        self.bereich_text.grid(row=7, column=0, columnspan=4, sticky="nsew")
        right.rowconfigure(7, weight=1)
        ttk.Label(right, text="Anlagen (one per line):", style="Card.TLabel").grid(row=8, column=0, sticky="w", pady=(8, 2))
        self.bereich_anlagen = tk.Text(right, height=4, wrap="none", font=self.fonts["small"], relief="solid", borderwidth=1)
        self.bereich_anlagen.grid(row=9, column=0, columnspan=4, sticky="ew")
        buttons = ttk.Frame(right, style="Card.TFrame")
        buttons.grid(row=10, column=0, columnspan=4, sticky="w", pady=(10, 0))
        ttk.Button(buttons, text="Save", style="Accent.TButton", command=self._bereich_save).pack(side="left")
        ttk.Button(buttons, text="Preview PDF", command=self._bereich_preview).pack(side="left", padx=(6, 0))
        ttk.Button(buttons, text="Open folder", command=self._bereich_open_folder).pack(side="left", padx=(6, 0))
        self._bereich_refresh_list()

    def _bereich_refresh_list(self, select: str | None = None) -> None:
        items = self.bereiche.all()
        current = select or (self._bereich_current().key if self._bereich_current() else None)
        self.bereich_list.delete(0, "end")
        for b in items:
            self.bereich_list.insert("end", ("✔ " if b.ready else "✖ ") + b.name)
        keys = [b.key for b in items]
        index = keys.index(current) if current in keys else 0
        if items:
            self.bereich_list.selection_set(index)
        self.bulk_bereich_box.configure(values=[b.name for b in items])
        self._bereich_show()

    def _bereich_current(self):
        try:
            selection = self.bereich_list.curselection()
        except tk.TclError:
            return None
        items = self.bereiche.all()
        return items[selection[0]] if selection and selection[0] < len(items) else None

    def _bereich_show(self) -> None:
        b = self._bereich_current()
        if b is None:
            return
        status = b.status()
        names = {"basis": "Base PDF", "unterschrift": "Signature", "text": "Anschreiben text",
                 "update": "Elektroniker update"}
        self.bereich_status.configure(text=("READY" if b.ready else "NOT READY") + " - " + "   ".join(
            f"{'✖' if is_missing(v) else '✔'} {names.get(k, k)}: {v}" for k, v in status.items() if k != "lebenslauf")
            + (f"\n{b.cv_note()}" if b.cv_note() else ""))
        for key, var in self.bereich_fields.items():
            var.set(getattr(b, key))
        self.bereich_position.set(b.letter_position)
        self.bereich_text.delete("1.0", "end")
        self.bereich_text.insert("1.0", "\n\n".join(b.paragraphs))
        self.bereich_anlagen.delete("1.0", "end")
        self.bereich_anlagen.insert("1.0", "\n".join(b.anlagen))

    def _bereich_save(self, quiet: bool = False) -> None:
        b = self._bereich_current()
        if b is None:
            return
        for key, var in self.bereich_fields.items():
            setattr(b, key, var.get().strip() or getattr(b, key))
        text = self.bereich_text.get("1.0", "end")
        b.paragraphs = [" ".join(p.split()) for p in re.split(r"\n\s*\n", text) if p.strip()]
        b.anlagen = [a.strip().lstrip("-–").strip() for a in self.bereich_anlagen.get("1.0", "end").splitlines() if a.strip()]
        try:
            b.letter_position = max(1, int(self.bereich_position.get()))
        except (tk.TclError, ValueError):
            pass
        b.save()
        self._bereich_refresh_list(b.key)
        if not quiet:
            self._set_status(f"Bereich '{b.name}' saved.")

    def _bereich_add_pages(self) -> None:
        """Append a PDF (e.g. the anabin printout) to the end of the base PDF."""
        b = self._bereich_current()
        if b is None:
            return
        if not b.file("basis").exists():
            self.show_error("Choose the base PDF first.")
            return
        name = filedialog.askopenfilename(parent=self, filetypes=[("PDF", "*.pdf"), ("All files", "*.*")])
        if not name:
            return
        try:
            count = b.add_pages(Path(name))
        except Exception as exc:
            self.show_error(f"Could not add this file: {exc}")
            return
        messagebox.showinfo("Base PDF", f"{count} page(s) added to the end. Check the Anlagen list matches.",
                            parent=self)
        self._bereich_refresh_list(b.key)

    def _bereich_file(self, kind: str) -> None:
        b = self._bereich_current()
        if b is None:
            return
        types = [("PDF", "*.pdf")] if kind == "basis" else [("Image", "*.png *.jpg *.jpeg")]
        name = filedialog.askopenfilename(parent=self, filetypes=types + [("All files", "*.*")])
        if not name:
            return
        try:
            b.set_file(kind, Path(name))
        except Exception as exc:
            self.show_error(f"Could not use this file: {exc}")
            return
        self._bereich_refresh_list(b.key)

    def _bereich_new(self) -> None:
        from tkinter import simpledialog
        name = simpledialog.askstring(APP_NAME, "Name of the new Bereich (e.g. Mechatroniker):", parent=self)
        if name and name.strip():
            b = self.bereiche.create(name.strip())
            self._bereich_refresh_list(b.key)

    def _bereich_preview(self) -> None:
        b = self._bereich_current()
        if b is None:
            return
        self._bereich_save(quiet=True)
        b = self._bereich_current()
        if not b.ready:
            self.show_warning("This Bereich is not ready yet: add the base PDF, the signature and the letter text.")
            return
        from bereiche import LetterTooLong, build_application
        from pflege_csv import Company
        sample = Company(name="Musterfirma GmbH", email="bewerbung@musterfirma.de", priority="A",
                         street="Musterstraße 1", city="70173 Stuttgart", ort="Stuttgart",
                         fach="Energie- und Gebäudetechnik")
        try:
            data = build_application(b, sample)
        except LetterTooLong as exc:
            self.show_warning(f"The Anschreiben does not fit on one page: {exc}. Shorten the text a little.")
            return
        target = b.path / "Vorschau.pdf"
        target.write_bytes(data)
        self._open_path(target)

    def _bereich_open_folder(self) -> None:
        b = self._bereich_current()
        if b is not None:
            self._open_path(b.path)

    @staticmethod
    def _open_path(path: Path) -> None:
        try:
            if sys.platform == "win32":
                os.startfile(str(path))   # type: ignore[attr-defined]
            else:
                subprocess.Popen(["xdg-open", str(path)])
        except OSError:
            pass

    def _bereiche_auto_import(self) -> None:
        """Find Bewerbungs_App.html / Bewerbungs_Bereiche*.zip on this PC and
        import what is still missing (in the background)."""
        store = self.bereiche

        def done(future) -> None:
            if future.exception() is not None:
                log.warning("Automatic import failed: %s", future.exception())
                return
            imported = future.result()
            if imported:
                log.info("Imported: %s", ", ".join(imported))
                self._set_status(f"Bereiche: {len(imported)} file(s) imported automatically.")
            self._bereich_refresh_list()

        self.worker.submit(store.auto_import, done)

    def _curated_paths(self, csv_path: Path, bereich) -> tuple[Path, Path]:
        return curated_paths(csv_path, bereich, self.bereiche.all())

    def _list_fits(self, csv_path: Path, bereich) -> bool:
        """False (after asking) when the file name says it is a list of
        another Bereich than the one chosen in "Apply as"."""
        guess = self._bereich_from_name(csv_path.name)
        if guess is None or bereich is None or guess.key == bereich.key:
            return True
        return self.ask_yes_no(
            f"The list '{csv_path.name}' looks like a {guess.name} list, but 'Apply as' is {bereich.name}.\n\n"
            f"Use it for {bereich.name} anyway?", title="Check the list", warning=True)

    def bulk_curate(self) -> None:
        """Smart curation of a raw company list -> <name>_kuratiert.xlsx and
        .csv next to it (with a Gmail "Sent" check per organisation when
        Gmail is connected); the curated CSV becomes the list to send."""
        if self._bulk_state in ("loading", "running", "paused"):
            return
        csv_path, bereich = Path(self.bulk_csv_var.get()), self._bulk_bereich()
        if not csv_path.is_file():
            self.show_warning("Choose the raw company list (CSV) first.")
            return
        if bereich is None:
            self.show_warning("Choose what you apply as (step 3) first.")
            return
        if not self._list_fits(csv_path, bereich):
            return
        gmail = self.gmail
        stop = {"flag": False}
        self._bulk_stop_curation = stop
        self.bulk_curate_button.state(["disabled"])
        self._bulk_set_reason("Curating the list...")

        def task():
            rows = read_csv(csv_path)
            sent = self.bereiche.sent_list()
            check = gmail.sent_to if gmail is not None else None
            curation = curate(rows, sent, check, bereich=bereich, one_per_org=True, stop=lambda: stop["flag"], progress=lambda n, total: self.worker.post(
                self._bulk_set_reason, f"Curating: checking Gmail 'Sent' {self._n(n)} / {self._n(total)} ..."))
            xlsx, out_csv = self._curated_paths(csv_path, bereich)
            write_workbook(curation, xlsx)
            write_curated_csv(curation, out_csv)
            return curation, xlsx, out_csv

        def done(future) -> None:
            self.bulk_curate_button.state(["!disabled"])
            error = future.exception()
            if error is not None:
                log.warning("Curation failed: %s", error)
                self._bulk_set_reason(f"Curation failed: {error}")
                return
            curation, xlsx, out_csv = future.result()
            counts = {p: sum(1 for c in curation.companies if c.priority == p) for p in PRIORITIES}
            gmail_note = "Gmail 'Sent' checked" if curation.gmail_checked else "Gmail NOT checked (not connected)"
            self.bulk_csv_var.set(str(out_csv))
            self.bulk_source_var.set("csv")
            self._remember_list(str(out_csv))
            if hasattr(self, "start_tab"):
                self._start_list_changed()
            self._bulk_set_reason(
                f"Curated: {self._n(len(curation.companies))} of {self._n(len(curation.rows))} companies "
                f"(A {counts['A']}, B {counts['B']}, C {counts['C']}, D {counts['D']}); {gmail_note}. "
                f"Saved {xlsx.name} - this list is now selected for sending.")
            if sys.platform == "win32":
                try:
                    os.startfile(str(xlsx))   # type: ignore[attr-defined]
                except OSError:
                    pass

        self.worker.submit(task, done)

    def _bulk_pick(self, var: tk.StringVar, label: str, pattern: str) -> None:
        name = filedialog.askopenfilename(parent=self, filetypes=[(label, pattern), ("All files", "*.*")])
        if name:
            var.set(name)
            self.config_obj.data["pflege_html"] = self.bulk_html_var.get()
            self._remember_list(self.bulk_csv_var.get())

    @staticmethod
    def _n(number: int) -> str:
        return f"{number:,}".replace(",", ".")

    def _bulk_save_settings(self) -> None:
        try:
            self.config_obj.data["bulk_delay_seconds"] = max(0, int(self.bulk_delay_var.get()))
            self.config_obj.data["bulk_daily_limit"] = max(1, int(self.bulk_limit_var.get()))
        except (tk.TclError, ValueError):
            return
        self._save_config()

    def bulk_start_run(self) -> None:
        if self._bulk_state in ("loading", "running", "paused"):
            return
        if self.gmail is None:
            self.show_warning("Connect Gmail first.")
            return
        folder = Path(self.folder_var.get())
        if not folder.is_dir():
            self.show_warning(f"The folder does not exist:\n{folder}")
            return
        self._bulk_save_settings()
        if self.bulk_source_var.get() == "csv":
            csv_path, bereich = Path(self.bulk_csv_var.get()), self._bulk_bereich()
            if not csv_path.is_file():
                self.show_warning("Choose the company list (CSV) first.")
                return
            if bereich is None or not bereich.ready:
                self.show_warning(f"The Bereich '{self.bulk_bereich_var.get()}' is not set up yet - open the tab "
                                  "'Bereiche' and add its base PDF, signature and letter text.")
                return
            priorities = [p for p, var in self.bulk_prio_vars.items() if var.get()]
            if not priorities:
                self.show_warning("Tick at least one priority (A-D).")
                return
            overrides = None
            if bereich.specialty_mode == "elektro":
                overrides = self._review_specialties(csv_path, bereich, priorities)
                if overrides is None:
                    return                          # cancelled: nothing is started
            if not self._review_sentences(csv_path, bereich, priorities):
                return                              # cancelled: nothing is started
            runner = CsvRunner(self.gmail, self.db, self.config_obj.data, csv_path, bereich, priorities,
                               sent=self.bereiche.sent_list(), fach_overrides=overrides,
                               one_per_org=True)
        else:
            runner = BulkRunner(self.gmail, self.db, self.config_obj.data)
        self._bulk, self._bulk_active, self._bulk_state = runner, True, "loading"
        self._bulk_reason, self._bulk_sent_times = "Reading the folder...", []
        self.bulk_tree.delete(*self.bulk_tree.get_children())

        def task() -> tuple[int, int]:
            pdfs = runner.scan(folder)
            skipped = getattr(runner, "skipped_at_start", {})
            note = ("; left out: " + ", ".join(f"{k} {len(v)}" for k, v in skipped.items())) if skipped else ""
            self.worker.post(self._bulk_set_reason, f"{self._n(pdfs)} to do{note} - loading your drafts...")
            drafts = runner.load_drafts(progress=lambda i, total: self.worker.post(
                self._bulk_set_reason, f"Loading drafts {self._n(i)} / {self._n(total)} ..."))
            return pdfs, drafts

        def done(future) -> None:
            error = future.exception()
            if error is not None:
                self._bulk_state, self._bulk_reason = "stopped", f"Could not start: {error}"
                self._bulk_active = False
            else:
                pdfs, drafts = future.result()
                log.info("Bulk run: %s PDFs, %s drafts", pdfs, drafts)
                self._bulk_started = time.monotonic()
                self._bulk_state = "running"
                self._bulk_schedule(0, "")
            self._bulk_refresh()

        self.worker.submit(task, done)
        self._bulk_refresh()
        self.after(500, self._bulk_tick)

    def _bulk_eta_text(self, runner: BulkRunner) -> str:
        """Speed and expected end: time per PDF (measured) + the pause
        between e-mails, and extra days when the daily limit is reached."""
        counts = runner.counts()
        remaining, sent_24h = counts["pending"], runner.sent_last_24h()
        handled = len(runner.items) - remaining
        step = sum(self._bulk_step_times) / len(self._bulk_step_times) if self._bulk_step_times else 2.0
        sent_share = (counts["sent"] + counts["dry_run"]) / handled if handled else 1.0
        per_pdf = step + runner.delay_seconds * 1.15 * sent_share
        text = (f"Speed: approx. {60 / max(per_pdf, 0.1):.1f} PDFs/min ({step:.1f} s per e-mail + "
                f"{runner.delay_seconds:.0f} s pause) · sent in the last 24 h: {sent_24h} of max. {runner.daily_limit}")
        if not remaining:
            return text
        to_send = remaining * sent_share
        room = max(0, runner.daily_limit - sent_24h)
        if to_send > room:
            days = 1 + int((to_send - room) // runner.daily_limit)
            return text + f" · about {self._n(int(to_send))} more e-mails: needs {days} more day(s) (daily limit)"
        end = datetime.now() + timedelta(seconds=remaining * per_pdf)
        return text + " · finished approx. " + end.strftime("%a %H:%M")

    def _bulk_set_reason(self, text: str) -> None:
        self._bulk_reason = text
        self._bulk_refresh()

    def bulk_toggle_pause(self) -> None:
        if self._bulk_state == "running":
            self._bulk_state, self._bulk_reason = "paused", "Paused by you - click 'Continue'."
        elif self._bulk_state == "paused":
            self._bulk_state = "running"
            self._bulk_schedule(0, "")
        self._bulk_refresh()

    def bulk_stop_run(self) -> None:
        curation_stop = getattr(self, "_bulk_stop_curation", None)
        if curation_stop is not None:
            curation_stop["flag"] = True
        if self._bulk_state in ("running", "paused", "loading"):
            self._bulk_state = "stopped"
            self._bulk_reason = "Stopped." + (" (after the current e-mail)" if self._bulk_in_flight else "")
            self._bulk_active = self._bulk_in_flight
        self._bulk_refresh()

    def bulk_retry_skipped(self) -> None:
        if self._bulk is None or self._bulk_state in ("loading", "running") or self._bulk_in_flight:
            return
        count = self._bulk.retry_skipped()
        if not count:
            self._bulk_set_reason("No skipped PDFs.")
            return
        runner = self._bulk
        self._bulk_active, self._bulk_state = True, "loading"
        self._bulk_reason = f"{count} skipped PDFs again - reloading drafts..."

        def done(future) -> None:
            self._bulk_state = "running" if future.exception() is None else "stopped"
            self._bulk_schedule(0, "")
            self._bulk_refresh()

        self.worker.submit(lambda: runner.load_drafts(), done)
        self._bulk_refresh()
        self.after(500, self._bulk_tick)

    def bulk_save_report(self) -> None:
        if self._bulk is None or not self._bulk.items:
            return
        target = filedialog.asksaveasfilename(parent=self, defaultextension=".csv",
                                              initialfile=f"bulk_report_{datetime.now():%Y-%m-%d_%H%M}.csv",
                                              filetypes=[("CSV", "*.csv")])
        if not target:
            return
        import csv
        with open(target, "w", newline="", encoding="utf-8-sig") as fh:
            writer = csv.writer(fh, delimiter=";")
            writer.writerow(["PDF", "Firma", "Ergebnis", "Empfänger", "Betreff", "Zeit", "Details"])
            for item in self._bulk.items:
                writer.writerow([item.path.name, item.company, BULK_STATE_TEXT[item.state], item.recipient,
                                 item.draft_subject, item.finished_at, item.detail])
        self._bulk_set_reason(f"Report saved: {target}")

    def _bulk_schedule(self, delay: float, reason: str) -> None:
        self._bulk_next_at = time.monotonic() + delay
        self._bulk_reason = reason

    def _bulk_tick(self) -> None:
        """Twice a second while a bulk run exists: start the next step when
        its time has come, and refresh the countdown."""
        if not self._bulk_active:
            self._bulk_refresh()
            return
        if (self._bulk_state == "running" and not self._bulk_in_flight and self._bulk is not None
                and time.monotonic() >= self._bulk_next_at):
            if self._bulk.done:
                self._bulk_state, self._bulk_active = "finished", False
                self._bulk_reason = "Finished - all PDFs of this run are done."
                self.done_sound_once()
            else:
                self._bulk_run_step()
        self._bulk_refresh()
        self.after(500, self._bulk_tick)

    def done_sound_once(self) -> None:
        if self.config_obj.data.get("play_sound", True):
            play_success_sound(fallback=self.bell)

    def _bulk_run_step(self) -> None:
        runner, dry_run = self._bulk, self.dry_run_active
        wait = runner.limit_wait()
        if wait > 0:
            when = (datetime.now() + timedelta(seconds=wait)).strftime("%a %H:%M")
            self._bulk_schedule(wait, f"Daily limit of {runner.daily_limit} e-mails reached - continues by "
                                      f"itself at {when}.")
            return
        self._bulk_in_flight = True
        self._bulk_step_start = time.monotonic()
        current = runner.items[runner.position]
        self.bulk_now.configure(text=f"Now: {current.path.name}")

        def done(future) -> None:
            self._bulk_in_flight = False
            self._bulk_step_times = (self._bulk_step_times + [time.monotonic() - self._bulk_step_start])[-30:]
            error = future.exception()
            if error is not None:          # unexpected: skip this PDF, keep going
                log.exception("Bulk step failed", exc_info=error)
                runner.position += 1
                self._bulk_schedule(1, f"Unexpected error, PDF skipped: {error}")
            else:
                self._bulk_after_step(future.result())
            if self._bulk_state == "stopped":
                self._bulk_active = False
            self._bulk_refresh()

        self.worker.submit(lambda: runner.step(dry_run), done)

    def _bulk_after_step(self, result) -> None:
        item = result.item
        if item is not None and not result.retry_same:
            tag = "sent" if item.state in ("sent", "dry_run") else "skipped"
            self.bulk_tree.insert("", 0, values=(item.finished_at, item.path.name, item.company,
                                                 BULK_STATE_TEXT[item.state], item.detail), tags=(tag,))
            if hasattr(self, "start_tree"):
                self.start_tree.insert("", 0, values=(item.finished_at, item.company or item.path.name,
                                                      BULK_STATE_TEXT[item.state], item.detail), tags=(tag,))
                extra = self.start_tree.get_children()
                if len(extra) > 1000:
                    self.start_tree.delete(*extra[1000:])
            children = self.bulk_tree.get_children()
            if len(children) > 1000:
                self.bulk_tree.delete(*children[1000:])
            if item.state == "sent":
                self._bulk_sent_times.append(time.monotonic())
                self.refresh_history()
                if self.config_obj.data.get("play_sound", True):
                    play_success_sound(fallback=self.bell)
        if self._bulk_state != "running":
            return
        if result.stop_reason:
            self._bulk_state, self._bulk_reason = "paused", f"Paused: {result.stop_reason}"
            if result.auth_problem:
                self._set_gmail_state("expired")
            return
        if result.pause_seconds:
            self._bulk_schedule(result.pause_seconds, f"Waiting: {item.detail}")
            return
        sent = item is not None and item.state in ("sent", "dry_run")
        self._bulk_schedule(self._bulk.next_delay() if sent else 0.2, "")

    def _bulk_refresh(self) -> None:
        self._bulk_refresh_main()
        if hasattr(self, "start_progress"):
            self.start_progress.configure(text=self.bulk_big.cget("text"))
            self.start_bar.configure(maximum=self.bulk_bar.cget("maximum"), value=self.bulk_bar.cget("value"))
            self.start_counts.configure(text=self.bulk_counts.cget("text"))
            self.start_state.configure(text=self.bulk_state_label.cget("text"))
            self.start_speed.configure(text=self.bulk_speed.cget("text"))
            self.start_pause.configure(text="▶ Continue" if self._bulk_state == "paused" else "⏸ Pause")

    def _bulk_refresh_main(self) -> None:
        runner = self._bulk
        if runner is None or not runner.items:
            self.bulk_big.configure(text="Not started." if runner is None else "No PDFs to do.")
            self.bulk_bar.configure(maximum=1, value=0)
            self.bulk_counts.configure(text="")
        else:
            total, counts = len(runner.items), runner.counts()
            handled = total - counts["pending"]
            self.bulk_big.configure(text=f"{self._n(handled)} of {self._n(total)} PDFs done "
                                         f"({handled * 100 // max(1, total)} %)")
            self.bulk_bar.configure(maximum=max(1, total), value=handled)
            sent_label = "Dry run" if self.dry_run_active else "Sent"
            self.bulk_counts.configure(text=(
                f"✔ {sent_label}: {self._n(counts['sent'] + counts['dry_run'])}     "
                f"✖ No draft: {self._n(counts['no_draft'])}     ⚠ Several drafts: {self._n(counts['ambiguous'])}     "
                f"✎ Draft unfinished: {self._n(counts['not_ready'])}     ? Name not readable: "
                f"{self._n(counts['no_company'])}     ! Problems: {self._n(counts['problem'])}     "
                + "".join(f"{BULK_STATE_TEXT[k]}: {self._n(v)}     " for k, v in counts.items()
                          if v and k not in ("sent", "dry_run", "no_draft", "ambiguous", "not_ready", "no_company",
                                             "problem", "pending"))
                + f"… Remaining: {self._n(counts['pending'])}"))
        state = {"idle": "Idle", "loading": "Starting", "running": "Running", "paused": "PAUSED",
                 "stopped": "Stopped", "finished": "Finished"}[self._bulk_state]
        reason = self._bulk_reason
        if self._bulk_state == "running" and not self._bulk_in_flight:
            left = self._bulk_next_at - time.monotonic()
            if left > 0.5:
                reason = (reason + " - " if reason else "") + f"next e-mail in {int(left + 0.5)} s"
        if self._bulk_in_flight:
            reason = "Working on the current PDF..."
        dry = "  [DRY-RUN: nothing is sent]" if self.dry_run_active else ""
        self.bulk_state_label.configure(text=f"{state}{dry}" + (f" - {reason}" if reason else ""))
        if runner is not None and runner.items and self._bulk_started:
            self.bulk_speed.configure(text=self._bulk_eta_text(runner))
        running = self._bulk_state in ("loading", "running", "paused")
        self.bulk_start.state(["disabled"] if running else ["!disabled"])
        self.bulk_pause.state(["!disabled"] if self._bulk_state in ("running", "paused") else ["disabled"])
        self.bulk_pause.configure(text="▶ Continue" if self._bulk_state == "paused" else "⏸ Pause")
        self.bulk_stop.state(["!disabled"] if running else ["disabled"])
        self.bulk_retry.state(["!disabled"] if runner is not None and not running else ["disabled"])

    def _build_attach_tab(self, tab: ttk.Frame) -> None:
        tab.columnconfigure(0, weight=2, uniform="cols")
        tab.columnconfigure(1, weight=3, uniform="cols")
        tab.rowconfigure(1, weight=1)

        # 1. Folder & connection
        setup = self._card(tab, "1  Folder and Gmail connection")
        setup.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 10))
        setup.columnconfigure(1, weight=1)
        ttk.Label(setup, text="Bewerbungen folder:", style="CardKey.TLabel").grid(row=0, column=0, sticky="w", padx=(0, 10))
        folder_entry = ttk.Entry(setup, textvariable=self.folder_var, state="readonly")
        folder_entry.grid(row=0, column=1, sticky="ew")
        self.browse_button = ttk.Button(setup, text="Browse...", command=self.browse_folder)
        self.browse_button.grid(row=0, column=2, padx=(8, 0))
        ttk.Button(setup, text="Open", command=lambda: open_in_file_manager(Path(self.folder_var.get()))).grid(
            row=0, column=3, padx=(8, 0))
        actions = ttk.Frame(setup, style="Card.TFrame")
        actions.grid(row=1, column=0, columnspan=4, sticky="ew", pady=(12, 0))
        self.connect_button = ttk.Button(actions, text="Connect Gmail", style="Accent.TButton",
                                         command=lambda: self.connect_gmail(interactive=True))
        self.connect_button.pack(side="left")
        self.scan_button = ttk.Button(actions, text="Scan for newest PDF", style="Accent.TButton",
                                      command=self.scan_newest)
        self.scan_button.pack(side="left", padx=(10, 0))
        self.dry_run_check = ttk.Checkbutton(
            actions, text="Dry-run mode (preview only - Gmail is never modified)",
            variable=self.dry_run_var, style="Card.TCheckbutton", command=self._on_dry_run_toggled)
        self.dry_run_check.pack(side="right")
        if self.force_dry_run:
            self.dry_run_check.state(["disabled"])
        auto_row = ttk.Frame(setup, style="Card.TFrame")
        auto_row.grid(row=2, column=0, columnspan=4, sticky="ew", pady=(10, 0))
        self.auto_check_check = ttk.Checkbutton(
            auto_row, text="Check automatically for new PDFs (no need to click Scan)",
            variable=self.auto_check_var, style="Card.TCheckbutton", command=self._on_auto_toggled)
        self.auto_check_check.pack(side="left")
        self.auto_send_check = ttk.Checkbutton(
            auto_row, text="Send e-mail automatically after attaching (only for one clear match)",
            variable=self.auto_send_var, style="Card.TCheckbutton", command=self._on_auto_send_toggled)
        self.auto_send_check.pack(side="right")
        batch_row = ttk.Frame(setup, style="Card.TFrame")
        batch_row.grid(row=3, column=0, columnspan=4, sticky="ew", pady=(4, 0))
        self.auto_batch_var = tk.BooleanVar(value=bool(self.config_obj.data.get("auto_batch", True)))
        self.auto_batch_check = ttk.Checkbutton(
            batch_row, text="Batch: handle EVERY new PDF, each into its own draft (not only the latest PDF)",
            variable=self.auto_batch_var, style="Card.TCheckbutton", command=self._on_auto_batch_toggled)
        self.auto_batch_check.pack(side="left")

        # 2. PDF card
        pdf_card = self._card(tab, "2  Application PDF")
        pdf_card.grid(row=1, column=0, sticky="nsew", padx=(0, 10))
        pdf_card.columnconfigure(1, weight=1)
        self.pdf_labels: dict[str, ttk.Label] = {}
        for row, (key, title) in enumerate((("file", "File"), ("company", "Company"), ("size", "File size"),
                                            ("modified", "Modified"), ("hash", "SHA-256"))):
            ttk.Label(pdf_card, text=title + ":", style="CardKey.TLabel").grid(row=row, column=0, sticky="nw", pady=4, padx=(0, 10))
            label = ttk.Label(pdf_card, text="-", style="CardValue.TLabel", wraplength=330, justify="left")
            label.grid(row=row, column=1, sticky="nw", pady=4)
            self.pdf_labels[key] = label
        self.edit_company_button = ttk.Button(pdf_card, text="Edit company...", command=self.edit_company)
        self.edit_company_button.grid(row=5, column=1, sticky="w", pady=(6, 0))
        self.pdf_notes = ttk.Label(pdf_card, text="", style="CardMuted.TLabel", wraplength=380, justify="left")
        self.pdf_notes.grid(row=6, column=0, columnspan=2, sticky="nw", pady=(12, 0))
        pdf_card.rowconfigure(7, weight=1)
        self.pick_pdf_button = ttk.Button(pdf_card, text="Choose a different PDF...", command=self.pick_pdf)
        self.pick_pdf_button.grid(row=8, column=0, columnspan=2, sticky="sw", pady=(10, 0))

        # 3. Matching draft card
        draft_card = self._card(tab, "3  Matching Gmail draft")
        draft_card.grid(row=1, column=1, sticky="nsew")
        draft_card.columnconfigure(0, weight=1)
        draft_card.rowconfigure(1, weight=1)
        self.banner = ttk.Label(draft_card, text="", style="BannerNeutral.TLabel", wraplength=640, justify="left")
        self.banner.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        tree_frame = ttk.Frame(draft_card, style="Card.TFrame")
        tree_frame.grid(row=1, column=0, sticky="nsew")
        tree_frame.columnconfigure(0, weight=1)
        tree_frame.rowconfigure(0, weight=1)
        columns = ("match", "subject", "recipient", "date")
        self.tree = ttk.Treeview(tree_frame, columns=columns, show="headings", height=5, selectmode="browse")
        for col, title, width, stretch in (("match", "Match", 115, False), ("subject", "Subject", 220, True),
                                           ("recipient", "Recipient", 170, True),
                                           ("date", "Last saved", 140, False)):
            self.tree.heading(col, text=title, anchor="w")
            self.tree.column(col, width=width, minwidth=80, anchor="w", stretch=stretch)
        self.tree.tag_configure(STRONG, foreground="#14532d")
        self.tree.tag_configure(POSSIBLE, foreground="#7a4500")
        self.tree.tag_configure(WEAK, foreground="#6b7280")
        self.tree.tag_configure("manual", foreground="#7f1d1d")
        tree_scroll = ttk.Scrollbar(tree_frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=tree_scroll.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        tree_scroll.grid(row=0, column=1, sticky="ns")
        self.tree.bind("<<TreeviewSelect>>", self._on_candidate_select)

        details = ttk.Frame(draft_card, style="Card.TFrame")
        details.grid(row=2, column=0, sticky="ew", pady=(10, 0))
        details.columnconfigure(1, weight=1)
        self.detail_labels: dict[str, ttk.Label] = {}
        for row, (key, title) in enumerate((("recipient", "Recipient"), ("subject", "Subject"),
                                            ("date", "Last saved"), ("attachments", "Existing attachments"),
                                            ("new", "New attachment"), ("why", "Why it matched"))):
            ttk.Label(details, text=title + ":", style="CardKey.TLabel").grid(row=row, column=0, sticky="nw", pady=3, padx=(0, 10))
            label = ttk.Label(details, text="-", style="CardValue.TLabel", wraplength=520, justify="left")
            label.grid(row=row, column=1, sticky="nw", pady=3)
            self.detail_labels[key] = label
        draft_card.bind("<Configure>", self._on_draft_card_resize)
        pdf_card.bind("<Configure>", self._on_pdf_card_resize)

        # Action buttons
        action_bar = ttk.Frame(tab)
        action_bar.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(12, 0))
        self.confirm_button = ttk.Button(action_bar, text="Confirm and Attach", style="Success.TButton",
                                         command=self.confirm_and_attach)
        self.confirm_button.pack(side="left")
        self.reject_button = ttk.Button(action_bar, text="Reject Match", command=self.reject_match)
        self.reject_button.pack(side="left", padx=(10, 0))
        self.select_other_button = ttk.Button(action_bar, text="Select Another Draft...", command=self.select_another_draft)
        self.select_other_button.pack(side="left", padx=(10, 0))
        self.cancel_button = ttk.Button(action_bar, text="Cancel", command=self.cancel_operation)
        self.cancel_button.pack(side="left", padx=(10, 0))
        self.action_hint = ttk.Label(action_bar, text="", style="Muted.TLabel", wraplength=480, justify="right")
        self.action_hint.pack(side="right")

    def _on_draft_card_resize(self, event: tk.Event) -> None:
        width = max(300, event.width - 60)
        self.banner.configure(wraplength=width)
        for label in self.detail_labels.values():
            label.configure(wraplength=max(240, width - 170))

    def _on_pdf_card_resize(self, event: tk.Event) -> None:
        width = max(220, event.width - 140)
        for label in self.pdf_labels.values():
            label.configure(wraplength=width)
        self.pdf_notes.configure(wraplength=max(240, event.width - 40))

    def _build_history_tab(self, tab: ttk.Frame) -> None:
        tab.columnconfigure(0, weight=1)
        tab.rowconfigure(1, weight=1)
        top = ttk.Frame(tab)
        top.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        ttk.Button(top, text="Refresh", command=self.refresh_history).pack(side="left")
        self.mark_success_button = ttk.Button(top, text="Mark as attached (checked in Gmail)",
                                              command=lambda: self._resolve_selected(STATUS_SUCCESS))
        self.mark_success_button.pack(side="left", padx=(8, 0))
        self.mark_failed_button = ttk.Button(top, text="Mark as not attached (allow retry)",
                                             command=lambda: self._resolve_selected(STATUS_FAILED))
        self.mark_failed_button.pack(side="left", padx=(8, 0))
        ttk.Checkbutton(top, text="Show dry runs", variable=self.show_dry_runs_var,
                        command=self.refresh_history).pack(side="right")

        frame = ttk.Frame(tab)
        frame.grid(row=1, column=0, sticky="nsew")
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)
        columns = ("date", "status", "pdf", "company", "subject", "recipient", "draft")
        self.history_tree = ttk.Treeview(frame, columns=columns, show="headings", selectmode="browse")
        for col, title, width, stretch in (("date", "Date", 150, False), ("status", "Status", 175, False),
                                           ("pdf", "PDF file", 240, True), ("company", "Company", 140, True),
                                           ("subject", "Draft subject", 200, True),
                                           ("recipient", "Recipient", 170, True), ("draft", "Draft ID", 110, False)):
            self.history_tree.heading(col, text=title, anchor="w")
            self.history_tree.column(col, width=width, minwidth=70, anchor="w", stretch=stretch)
        self.history_tree.tag_configure(STATUS_SUCCESS, foreground="#14532d")
        self.history_tree.tag_configure(STATUS_ALREADY_ATTACHED, foreground="#14532d")
        self.history_tree.tag_configure(STATUS_FAILED, foreground="#991b1b")
        self.history_tree.tag_configure(STATUS_UNVERIFIED, foreground="#9a3412", background="#fff7ed")
        self.history_tree.tag_configure(STATUS_IN_PROGRESS, foreground="#9a3412", background="#fff7ed")
        self.history_tree.tag_configure(STATUS_DRY_RUN, foreground="#6b7280")
        scroll = ttk.Scrollbar(frame, orient="vertical", command=self.history_tree.yview)
        hscroll = ttk.Scrollbar(frame, orient="horizontal", command=self.history_tree.xview)
        self.history_tree.configure(yscrollcommand=scroll.set, xscrollcommand=hscroll.set)
        self.history_tree.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")
        hscroll.grid(row=1, column=0, sticky="ew")
        self.history_tree.bind("<<TreeviewSelect>>", self._on_history_select)
        self.history_details = tk.Text(tab, height=10, wrap="word", relief="flat", background="#ffffff",
                                       foreground=COLORS["text"], font=self.fonts["small"], padx=10, pady=8)
        self.history_details.grid(row=2, column=0, sticky="ew", pady=(8, 0))
        self.history_details.configure(state="disabled")

    def _build_log_tab(self, tab: ttk.Frame) -> None:
        tab.columnconfigure(0, weight=1)
        tab.rowconfigure(0, weight=1)
        self.log_text = tk.Text(tab, wrap="word", relief="flat", background="#ffffff",
                                foreground=COLORS["text"], font=self.fonts["mono"], padx=10, pady=8)
        scroll = ttk.Scrollbar(tab, orient="vertical", command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=scroll.set, state="disabled")
        self.log_text.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")
        bottom = ttk.Frame(tab)
        bottom.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        ttk.Label(bottom, text="Full log file (OAuth secrets are never logged):", style="Muted.TLabel").pack(side="left")
        ttk.Button(bottom, text="Open log folder",
                   command=lambda: open_in_file_manager(self.paths.log_dir)).pack(side="right")

    def _build_statusbar(self) -> None:
        bar = ttk.Frame(self, style="Status.TFrame", padding=(20, 7))
        bar.pack(fill="x", side="bottom", pady=(12, 0))
        self.status_label = ttk.Label(bar, text="Ready.", style="Status.TLabel")
        self.status_label.pack(side="left", fill="x", expand=True)
        self.progress = ttk.Progressbar(bar, mode="determinate", length=180, value=0)
        self.progress.pack(side="right")

    # ------------------------------------------------------------------
    # Generic helpers
    # ------------------------------------------------------------------
    def _poll(self) -> None:
        try:
            self.worker.poll()
            lines = []
            while True:
                try:
                    lines.append(self.log_queue.get_nowait())
                except queue.Empty:
                    break
            if lines:
                self.log_text.configure(state="normal")
                self.log_text.insert("end", "\n".join(lines) + "\n")
                self.log_text.see("end")
                self.log_text.configure(state="disabled")
        finally:
            self.after(self.POLL_MS, self._poll)

    def _set_status(self, text: str) -> None:
        text = " ".join(text.split())
        self.status_label.configure(text=text if len(text) <= 170 else text[:169] + "…")

    def _run_task(
        self,
        status: str,
        fn: Callable[[], Any],
        on_success: Callable[[Any], None],
        on_error: Callable[[BaseException], None] | None = None,
    ) -> None:
        """Run fn on the worker thread; call on_success/on_error on the Tk thread."""
        self.busy = True
        self._set_status(status)
        self.progress.configure(mode="indeterminate")
        self.progress.start(12)
        self._refresh_buttons()

        def done(future: Future) -> None:
            self.busy = False
            self.progress.stop()
            self.progress.configure(mode="determinate", value=0)
            self._refresh_buttons()
            error = future.exception()
            if error is None:
                on_success(future.result())
            elif on_error is not None:
                on_error(error)
            else:
                self._handle_error(error)

        self.worker.submit(fn, done)

    def _handle_error(self, error: BaseException, context: str = "") -> None:
        if isinstance(error, GmailAuthError):
            self._set_gmail_state("expired")
        log.error("%s%s", f"{context}: " if context else "", error,
                  exc_info=(type(error), error, error.__traceback__) if not isinstance(error, (GmailError, AttachError, ScanError)) else None)
        message = str(error) or type(error).__name__
        if not isinstance(error, (GmailError, AttachError, ScanError)):
            message = f"Unexpected error: {type(error).__name__}: {message}\n\nDetails are in the log file."
        self._set_status(message.splitlines()[0])
        self.show_error(message)

    def _on_tk_exception(self, exc_type: type, exc: BaseException, tb: Any) -> None:
        log.error("Unhandled GUI error: %s", "".join(traceback.format_exception(exc_type, exc, tb)))
        self.show_error(f"Unexpected error: {exc}\n\nDetails are in the log file.")

    def _set_banner(self, kind: str, text: str) -> None:
        icon = BANNER_ICONS.get(kind, "")
        self.banner.configure(style=f"Banner{kind.title()}.TLabel", text=f"{icon}  {text}" if text else "")

    # Overridable interaction methods (tests replace these) -------------
    @_modal
    def show_info(self, message: str, title: str = APP_NAME) -> None:
        messagebox.showinfo(title, message, parent=self)

    @_modal
    def show_warning(self, message: str, title: str = APP_NAME) -> None:
        messagebox.showwarning(title, message, parent=self)

    @_modal
    def show_error(self, message: str, title: str = APP_NAME) -> None:
        messagebox.showerror(title, message, parent=self)

    @_modal
    def ask_yes_no(self, message: str, title: str = APP_NAME, warning: bool = False) -> bool:
        icon = messagebox.WARNING if warning else messagebox.QUESTION
        return bool(messagebox.askyesno(title, message, parent=self, icon=icon))

    def _review_specialties(self, csv_path: Path, bereich, priorities) -> dict[str, str] | None:
        """Elektroniker: show the detected specialty of every company and let
        the user change it before anything is built or sent.  Corrections are
        kept in the Bereich folder (fachrichtungen.json, by e-mail address)."""
        from pflege_csv import bereich_rules, select_companies
        saved_path = bereich.path / "fachrichtungen.json"
        try:
            saved = json.loads(saved_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            saved = {}
        companies, _ = select_companies(read_csv(csv_path), self.bereiche.sent_list(), **bereich_rules(bereich),
                                        one_per_org=True)
        companies = [c for c in companies if c.priority in set(priorities)]
        for c in companies:
            c.detected = c.fach                     # type: ignore[attr-defined]
            if c.email in saved:
                c.fach = saved[c.email]
        result = self.ask_specialties(companies)
        if result is None:
            return None
        changes = {c.email: result[c.email] for c in companies if result.get(c.email, c.fach) != c.detected}
        saved.update(changes)
        for c in companies:                          # back to "as detected": forget the old correction
            if c.email in saved and c.email not in changes:
                saved.pop(c.email)
        try:
            saved_path.write_text(json.dumps(saved, ensure_ascii=False, indent=1), encoding="utf-8")
        except OSError:
            pass
        return {c.email: result.get(c.email, c.fach) for c in companies}

    def _review_sentences(self, csv_path: Path, bereich, priorities) -> bool:
        """Job Finder lists: show every company sentence with its source
        before anything is built (True = go on; lists without sentences: True)."""
        from pflege_csv import bereich_rules, select_companies
        companies, _ = select_companies(read_csv(csv_path), self.bereiche.sent_list(), **bereich_rules(bereich),
                                        one_per_org=True)
        companies = [c for c in companies if c.priority in set(priorities)]
        if getattr(bereich, "job_mode", False) or not any(c.satz_status or c.firmensatz for c in companies):
            return True                     # jobs: no Ausbildung sentences (the web window shows the aspect)
        return bool(self.ask_sentences(companies))

    @_modal
    def ask_sentences(self, companies: list) -> bool:
        return SentenceDialog(self, companies).show()

    @_modal
    def ask_specialties(self, companies: list) -> dict[str, str] | None:
        return SpecialtyDialog(self, companies, self.fonts).show()

    @_modal
    def ask_company(self, filename: str, explanation: str, initial: str) -> str | None:
        return CompanyDialog(self, filename, explanation, initial).show()

    @_modal
    def ask_confirm_plan(self, plan: AttachPlan, match: DraftMatch | None, manual: bool) -> bool:
        dialog = ConfirmAttachDialog(self, plan, match, self.dry_run_active, manual, self.fonts,
                                     send=self.send_enabled)
        return bool(dialog.show())

    @_modal
    def ask_pick_draft(self, matches: list[DraftMatch]) -> DraftMatch | None:
        return DraftPickerDialog(self, matches, self.rejected_draft_ids, self.company or "").show()

    @_modal
    def ask_pick_pdf(self, candidates: list) -> Path | None:
        return PdfPickerDialog(self, candidates).show()

    @_modal
    def ask_directory(self, initial: str) -> str:
        return filedialog.askdirectory(parent=self, initialdir=initial, title="Select the Bewerbungen folder")

    @_modal
    def ask_credentials_file(self) -> str:
        return filedialog.askopenfilename(
            parent=self, title="Select the OAuth client JSON file (Desktop app)",
            filetypes=[("JSON files", "*.json"), ("All files", "*.*")])

    # ------------------------------------------------------------------
    # State display
    # ------------------------------------------------------------------
    @property
    def dry_run_active(self) -> bool:
        return self.force_dry_run or bool(self.dry_run_var.get())

    @property
    def send_enabled(self) -> bool:
        return bool(self.auto_send_var.get())

    def _save_config(self) -> None:
        try:
            self.config_obj.save()
        except OSError as exc:
            log.warning("Could not save settings: %s", exc)

    def _on_auto_toggled(self) -> None:
        self.config_obj.auto_check = bool(self.auto_check_var.get())
        self._save_config()
        self._watch_text = ""
        self._show_watch_status()
        log.info("Automatic checking %s", "enabled" if self.config_obj.auto_check else "disabled")

    def _on_auto_batch_toggled(self) -> None:
        self.config_obj.data["auto_batch"] = bool(self.auto_batch_var.get())
        self._save_config()
        self._watch_text = ""
        self._show_watch_status()
        log.info("Batch mode %s", "enabled" if self.config_obj.data["auto_batch"] else "disabled")

    def _on_auto_send_toggled(self) -> None:
        if self.auto_send_var.get() and not self.ask_yes_no(
                "Enable automatic sending?\n\n"
                "From now on the app works on its own: it watches the folder (every new PDF in batch "
                "mode, otherwise the LATEST PDF), finds the draft for that company (for the latest "
                "PDF also your latest draft, if it mentions the company) and SENDS the e-mail with "
                "the PDF attached - no dialog, no click. A chime plays when it was sent.\n\n"
                "A draft is only sent when it has a recipient, a subject and text. A sent "
                "e-mail cannot be recalled. While dry-run mode is on, nothing is sent.", title="Automatic sending", warning=True):
            self.auto_send_var.set(False)
        self.config_obj.auto_send = bool(self.auto_send_var.get())
        self._save_config()
        log.info("Automatic sending %s", "enabled" if self.config_obj.auto_send else "disabled")
        self._update_dry_run_ui()
        self._watch_text = ""
        self._show_watch_status()

    def _update_dry_run_ui(self) -> None:
        if self.dry_run_active:
            self.mode_pill.configure(text="DRY-RUN: Gmail is not modified", style="PillDry.TLabel")
            self.confirm_button.configure(text="Confirm (Dry Run)")
        elif self.send_enabled:
            self.mode_pill.configure(text="LIVE: attach AND SEND automatically", style="PillLive.TLabel")
            self.confirm_button.configure(text="Confirm, Attach and Send")
        else:
            self.mode_pill.configure(text="LIVE: drafts will be updated", style="PillLive.TLabel")
            self.confirm_button.configure(text="Confirm and Attach")

    def _on_dry_run_toggled(self) -> None:
        if self.force_dry_run:
            self.dry_run_var.set(True)
            return
        self.config_obj.dry_run = bool(self.dry_run_var.get())
        try:
            self.config_obj.save()
        except OSError as exc:
            log.warning("Could not save settings: %s", exc)
        log.info("Dry-run mode %s", "enabled" if self.dry_run_active else "disabled")
        self._update_dry_run_ui()
        self._watch_text = ""
        self._show_watch_status()

    def _set_gmail_state(self, state: str) -> None:
        self.gmail_state = state
        if state == "connected" and self.gmail is not None:
            self.gmail_pill.configure(text=f"● Gmail: {self.gmail.account_email or 'connected'}", style="PillOn.TLabel")
            self.connect_button.configure(text="Reconnect Gmail")
        elif state == "connecting":
            self.gmail_pill.configure(text="● Gmail: connecting...", style="PillWarn.TLabel")
        elif state == "expired":
            self.gmail = None
            self.gmail_pill.configure(text="● Gmail: sign-in expired", style="PillWarn.TLabel")
            self.connect_button.configure(text="Connect Gmail")
        else:
            self.gmail = None
            self.gmail_pill.configure(text="● Gmail: not connected", style="PillOff.TLabel")
            self.connect_button.configure(text="Connect Gmail")
        self._refresh_buttons()
        if hasattr(self, "banner"):          # (not while the window is being built)
            self._watch_text = ""
            self._show_watch_status()

    def _refresh_buttons(self) -> None:
        def enable(widget: ttk.Widget, on: bool) -> None:
            widget.state(["!disabled"] if on else ["disabled"])

        idle = not self.busy
        enable(self.connect_button, idle)
        enable(self.scan_button, idle)
        enable(self.browse_button, idle)
        enable(self.pick_pdf_button, idle)
        enable(self.edit_company_button, idle and self.current_pdf is not None)
        can_confirm = (idle and self.selected_match is not None and self.current_pdf is not None
                       and self.gmail is not None and self.company is not None)
        enable(self.confirm_button, can_confirm)
        enable(self.reject_button, idle and self.selected_match is not None)
        enable(self.select_other_button, idle and self.drafts is not None and self.company is not None)
        enable(self.cancel_button, idle and self.current_pdf is not None)

        hint = ""
        if idle and self.current_pdf is not None and self.selected_match is None:
            if self.outcome is not None and self.outcome.status == MULTIPLE:
                hint = "Select the correct draft in the list to continue."
            elif self.outcome is not None and self.outcome.is_stop:
                hint = "Nothing will be attached automatically. Edit the company name or select a draft manually."
            elif self.gmail is None:
                hint = "Connect Gmail to find the matching draft."
        self.action_hint.configure(text=hint)

    def _reset_workflow(self, keep_status: bool = False) -> None:
        self._auto_flow = False
        self.current_pdf = None
        self.parse_result = None
        self.company = None
        self.drafts = None
        self.outcome = None
        self.selected_match = None
        self.manual_match = None
        self.rejected_draft_ids = set()
        for label in self.pdf_labels.values():
            label.configure(text="-")
        self.pdf_notes.configure(text="")
        self._clear_candidates()
        self._set_banner("neutral", "Click 'Scan for newest PDF' to start. Exactly one PDF is processed per run.")
        if not keep_status:
            self._set_status("Ready.")
        self._watch_text = ""
        self._show_watch_status()
        self._refresh_buttons()

    def _clear_candidates(self) -> None:
        self.tree.delete(*self.tree.get_children())
        self._tree_items = {}
        for label in self.detail_labels.values():
            label.configure(text="-")

    def _show_pdf(self, pdf: PdfFile, notes: list[str]) -> None:
        self.pdf_labels["file"].configure(text=pdf.name)
        self.pdf_labels["company"].configure(text=self.company or "(not determined)")
        self.pdf_labels["size"].configure(text=human_size(pdf.size))
        self.pdf_labels["modified"].configure(text=datetime.fromtimestamp(pdf.mtime).strftime("%Y-%m-%d %H:%M:%S"))
        self.pdf_labels["hash"].configure(text=f"{pdf.sha256[:16]}...{pdf.sha256[-8:]}")
        self.pdf_notes.configure(text="\n".join(notes))

    def _show_match_details(self, match: DraftMatch | None, note: str = "") -> None:
        if match is None:
            for label in self.detail_labels.values():
                label.configure(text="-")
            if note:
                self.detail_labels["why"].configure(text=note)
            return
        draft = match.draft
        self.detail_labels["recipient"].configure(text=draft.recipients_display())
        self.detail_labels["subject"].configure(text=draft.subject or "(no subject)")
        self.detail_labels["date"].configure(text=draft.date_display)
        self.detail_labels["attachments"].configure(text=draft.attachments_display())
        if self.current_pdf is not None:
            duplicate = [a for a in draft.attachments if a.filename.casefold() == self.current_pdf.name.casefold()]
            new_text = f"{self.current_pdf.name} ({human_size(self.current_pdf.size)})"
            if duplicate:
                new_text += "  -  WARNING: a file with this name is already attached"
            self.detail_labels["new"].configure(text=new_text)
        why = f"{match.strength_label}: {match.evidence_summary()}"
        if note:
            why = f"{why}\n{note}"
        self.detail_labels["why"].configure(text=why)

    # ------------------------------------------------------------------
    # Folder / settings / credentials
    # ------------------------------------------------------------------
    def browse_folder(self) -> None:
        if self.busy:
            return
        chosen = self.ask_directory(self.folder_var.get())
        if not chosen:
            return
        folder = Path(chosen)
        self.folder_var.set(str(folder))
        self.config_obj.watch_folder = folder
        try:
            self.config_obj.save()
        except OSError as exc:
            log.warning("Could not save settings: %s", exc)
        log.info("Bewerbungen folder set to %s", folder)
        self._reset_workflow()

    @_modal
    def open_settings(self) -> None:
        if self.busy:
            return
        if SettingsDialog(self, self.config_obj).show():
            try:
                self.config_obj.save()
                log.info("Settings saved")
            except OSError as exc:
                self.show_error(f"Could not save settings: {exc}")
            if self.current_pdf is not None:
                self.show_info("Settings saved. Scan again to apply the new file name rules.")

    def select_credentials_file(self) -> bool:
        chosen = self.ask_credentials_file()
        if not chosen:
            return False
        try:
            install_client_secret_file(Path(chosen), self.paths)
        except (CredentialsFileError, OSError) as exc:
            self.show_error(f"This file cannot be used:\n\n{exc}")
            return False
        self.show_info("OAuth credentials saved. You can now connect Gmail.")
        return True

    # ------------------------------------------------------------------
    # Gmail connection
    # ------------------------------------------------------------------
    def connect_gmail(self, interactive: bool = True) -> None:
        if self.busy:
            return
        if interactive and not self.paths.client_secret_file.exists():
            self.show_info(
                "To connect Gmail, select the OAuth client file (JSON) you created in the Google "
                "Cloud Console (type 'Desktop app'). See README.md for step-by-step instructions.")
            if not self.select_credentials_file():
                return
        self._set_gmail_state("connecting")

        def url_callback(url: str) -> None:
            self.worker.post(self._set_status, "Complete the sign-in in your browser. "
                                               "(If no browser opened, see the Activity log.)")
            log.info("If your browser did not open, visit this sign-in link: %s", url)

        def task() -> GmailClient:
            return self.gmail_factory(
                self.paths, self.token_store, interactive=interactive,
                timeout_seconds=self.config_obj.oauth_timeout_seconds, url_callback=url_callback)

        def on_success(client: GmailClient) -> None:
            self.gmail = client
            self._reconnect_delay = self.RECONNECT_FIRST_SECONDS
            self._set_gmail_state("connected")
            self._set_status(f"Connected to Gmail as {client.account_email}.")
            self._run_recovery_then_continue()

        def on_error(error: BaseException) -> None:
            if not interactive:
                self._set_gmail_state("expired" if isinstance(error, GmailAuthError) else "disconnected")
                self._set_status(f"Gmail not connected: {error}")
                log.info("Automatic Gmail connection failed: %s", error)
                return
            self._set_gmail_state("disconnected")
            self._handle_error(error)

        status = ("Waiting for the Google sign-in in your browser..." if interactive
                  else "Connecting to Gmail with the saved authorization...")
        self._run_task(status, task, on_success, on_error)

    def _scan_bounces(self) -> None:
        """E-mails that came back: their addresses never get an application again."""
        if self.gmail is None:
            self.show_info("Connect Gmail first.", title="Bounces")
            return
        gmail = self.gmail

        def task() -> list[str]:
            found = gmail.find_bounces()
            return [b["address"] for b in found if self.db.add_bounce(b["address"], b["reason"], b["message_id"])]

        def done(future) -> None:
            try:
                new = future.result()
            except Exception as exc:                    # noqa: BLE001
                self.show_info(f"Bounce check failed: {exc}", title="Bounces")
                return
            known = [b["address"] for b in self.db.bounces()]
            self.show_info(f"{len(new)} new undeliverable addresses"
                           + (":\n" + "\n".join(new[:20]) if new else ".")
                           + f"\n\nAll known ({len(known)}) never get an application again; the company is "
                             "written to at its next own address.", title="Bounces")

        self.worker.submit(task, done)

    def disconnect_gmail(self) -> None:
        if self.busy:
            return
        if not self.ask_yes_no("Disconnect Gmail and remove the stored authorization from this computer?"):
            return
        self._run_task("Disconnecting...", lambda: revoke_token(self.token_store),
                       lambda _r: (self._set_gmail_state("disconnected"),
                                   self._set_status("Gmail disconnected; token removed.")))

    def _run_recovery_then_continue(self) -> None:
        if not self.db.list_incomplete() or self.gmail is None:
            self._continue_after_connect()
            return
        manager = AttachmentManager(self.gmail, self.db)

        def on_success(messages: list[str]) -> None:
            self.refresh_history()
            if messages:
                text = ("Earlier interrupted or unverified operations were checked:\n\n"
                        + "\n".join(f"- {m}" for m in messages))
                if self.auto_check_var.get() and self.send_enabled:
                    log.info(text)          # no dialog: it would pause the automatic mode
                else:
                    self.show_info(text)
            self._continue_after_connect()

        self._run_task("Checking earlier interrupted operations...", manager.recover_interrupted, on_success)

    def _continue_after_connect(self) -> None:
        if self.current_pdf is not None and self.company:
            self.load_drafts_and_match()
        else:
            self._refresh_buttons()

    # ------------------------------------------------------------------
    # Scanning
    # ------------------------------------------------------------------
    def _make_scanner(self) -> FileScanner:
        return FileScanner(self.db, self.config_obj.scanner)

    def _ensure_folder(self) -> Path | None:
        folder = Path(self.folder_var.get())
        if folder.is_dir():
            return folder
        if not folder.exists() and self.ask_yes_no(
                f"The folder does not exist:\n{folder}\n\nCreate it now?"):
            try:
                folder.mkdir(parents=True, exist_ok=True)
                log.info("Created folder %s", folder)
                return folder
            except OSError as exc:
                self.show_error(f"Could not create the folder: {exc}")
                return None
        if folder.exists():
            self.show_error(f"This is not a folder:\n{folder}")
        return None

    def scan_newest(self) -> None:
        if self.busy:
            return
        folder = self._ensure_folder()
        if folder is None:
            return
        self._reset_workflow()
        scanner = self._make_scanner()
        self._run_task(f"Scanning {folder} ...", lambda: scanner.scan(folder), self._on_scan_result)

    def _on_scan_result(self, result: ScanResult) -> None:
        if result.selected is None:
            details = "\n".join(f"- {s.name}: {s.reason}" for s in result.skipped[:10])
            self._set_banner("info", result.message + (f"\n\nSkipped:\n{details}" if details else ""))
            self._set_status(result.message)
            return
        notes = []
        newer = [s for s in result.skipped if s.name != result.selected.name]
        if newer:
            notes.append("Skipped files:\n" + "\n".join(f"- {s.name}: {s.reason}" for s in newer[:6]))
        if result.previous_failure is not None:
            notes.append(f"Note: a previous attempt on {result.previous_failure.local_time()} failed: "
                         f"{result.previous_failure.error_message or 'unknown error'}")
        self._set_status(result.message)
        self._select_pdf(result.selected, notes)

    def _select_pdf(self, pdf: PdfFile, notes: list[str], auto: bool = False) -> None:
        self.current_pdf = pdf
        self._auto_flow = auto
        self.rejected_draft_ids = set()
        parser = FilenameParser(self.config_obj.filename_parser)
        self.parse_result = parser.parse(pdf.name)
        notes = list(self.parse_result.notes) + notes
        if self.parse_result.ok:
            self.company = self.parse_result.company
        else:
            self.company = None
            self._show_pdf(pdf, notes)
            company = self.ask_company(
                pdf.name,
                "The company name could not be determined from the file name:\n"
                f"{self.parse_result.error}\n\nPlease enter the company name.",
                self.parse_result.suggestion)
            if not company:
                self._set_banner("warn", "No company name - nothing will be attached. Use 'Edit company...' "
                                         "to enter it.")
                self._refresh_buttons()
                return
            self.company = company
            notes.insert(0, "Company name entered manually.")
        self._show_pdf(pdf, notes)
        log.info("PDF %s -> company '%s'", pdf.name, self.company)
        if self.gmail is None:
            self._set_banner("info", f"Company: {self.company}. Connect Gmail to find the matching draft.")
            self._refresh_buttons()
            return
        self.load_drafts_and_match()

    def pick_pdf(self) -> None:
        if self.busy:
            return
        folder = self._ensure_folder()
        if folder is None:
            return
        scanner = self._make_scanner()

        def on_list(candidates: list) -> None:
            if not candidates:
                self.show_info("No PDF files found in the folder.")
                return
            chosen = self.ask_pick_pdf(candidates)
            if chosen is None:
                return
            self._reset_workflow()
            self._run_task(f"Checking {chosen.name} ...", lambda: scanner.check_single(chosen),
                           lambda pdf: self._select_pdf(pdf, ["Chosen manually."]))

        self._run_task("Listing PDF files...", lambda: scanner.list_candidates(folder), on_list)

    def edit_company(self) -> None:
        if self.busy or self.current_pdf is None:
            return
        company = self.ask_company(
            self.current_pdf.name,
            "Correct the company name if it was not extracted correctly. Matching is repeated "
            "with the new name.",
            self.company or (self.parse_result.suggestion if self.parse_result else ""))
        if not company or company == self.company:
            return
        self.company = company
        self.selected_match = None
        self.manual_match = None
        self.pdf_labels["company"].configure(text=company)
        log.info("Company name changed manually to '%s'", company)
        if self.gmail is not None:
            self.load_drafts_and_match()
        else:
            self._set_banner("info", f"Company: {company}. Connect Gmail to find the matching draft.")
            self._refresh_buttons()

    # ------------------------------------------------------------------
    # Matching
    # ------------------------------------------------------------------
    def load_drafts_and_match(self) -> None:
        if self.gmail is None or self.company is None:
            return
        gmail = self.gmail
        max_drafts = int(self.config_obj.matching.get("max_drafts", 500))

        def progress(done: int, total: int) -> None:
            self.worker.post(self._set_status, f"Reading Gmail drafts ({done}/{total})...")

        def task() -> tuple[list[DraftInfo], bool]:
            return gmail.fetch_all_drafts(max_drafts=max_drafts, progress=progress)

        def on_success(result: tuple[list[DraftInfo], bool]) -> None:
            self.drafts, self.drafts_truncated = result
            self._apply_matching()

        self._run_task("Reading Gmail drafts...", task, on_success)

    def _apply_matching(self) -> None:
        if self.drafts is None or self.company is None:
            return
        engine = MatchingEngine(self.config_obj.matching.get("generic_email_domains", []))
        considered = [d for d in self.drafts if d.draft_id not in self.rejected_draft_ids]
        self.outcome = engine.match(self.company, considered)
        self.selected_match = None
        self.manual_match = None
        self._populate_candidates()
        outcome = self.outcome
        suffix = ""
        if self.drafts_truncated:
            suffix = f" (only the first {len(self.drafts)} drafts were checked)"
        if self.rejected_draft_ids:
            suffix += f" ({len(self.rejected_draft_ids)} rejected draft(s) excluded)"
        kind = {SINGLE_STRONG: "ok", SINGLE_POSSIBLE: "warn", MULTIPLE: "warn",
                WEAK_ONLY: "stop", NO_MATCH: "stop"}[outcome.status]
        self._set_banner(kind, outcome.message + suffix)
        self._set_status(f"{len(self.drafts)} draft(s) checked for '{self.company}'.")
        log.info("Matching '%s': %s", self.company, outcome.status)
        if self._auto_flow:
            self._continue_automatically()

    def _populate_candidates(self) -> None:
        self._clear_candidates()
        outcome = self.outcome
        if outcome is None:
            return
        rows: list[tuple[DraftMatch, str]] = []
        if self.manual_match is not None:
            rows.append((self.manual_match, "manual"))
        for match in outcome.candidates + outcome.weak_candidates:
            if self.manual_match is not None and match.draft.draft_id == self.manual_match.draft.draft_id:
                continue
            rows.append((match, match.strength))
        for match, tag in rows:
            draft = match.draft
            label = "Manually selected" if tag == "manual" else match.strength_label
            item = self.tree.insert("", "end", values=(label, draft.subject or "(no subject)",
                                                       draft.primary_recipient(), draft.date_display), tags=(tag,))
            self._tree_items[item] = match
        preselect = None
        if self.manual_match is not None:
            preselect = self.manual_match
        elif outcome.status in (SINGLE_STRONG, SINGLE_POSSIBLE):
            preselect = outcome.proposed
        if preselect is not None:
            for item, match in self._tree_items.items():
                if match is preselect:
                    self.tree.selection_set(item)
                    self.tree.see(item)
                    break
            self.selected_match = preselect
            self._show_match_details(preselect)
        elif not rows:
            self._show_match_details(None, "No candidate drafts.")
        self._refresh_buttons()

    def _on_candidate_select(self, _event: Any = None) -> None:
        selection = self.tree.selection()
        if not selection:
            return
        match = self._tree_items.get(selection[0])
        if match is None:
            return
        if match is self.manual_match or match.strength in (STRONG, POSSIBLE):
            self.selected_match = match
            self._show_match_details(match)
        else:
            self.selected_match = None
            self._show_match_details(match, "Weak matches cannot be confirmed directly. If this really is the "
                                            "right draft, use 'Select Another Draft...' to choose it manually.")
        self._refresh_buttons()

    def reject_match(self) -> None:
        if self.busy or self.selected_match is None:
            return
        rejected = self.selected_match
        self.rejected_draft_ids.add(rejected.draft.draft_id)
        log.info("User rejected draft %s ('%s') for '%s'", rejected.draft.draft_id,
                 rejected.draft.subject, self.company)
        self._apply_matching()
        if self.outcome is not None and self.outcome.status in (SINGLE_STRONG, SINGLE_POSSIBLE):
            self._set_banner("warn", "The rejected draft was removed. " + self.outcome.message)

    def select_another_draft(self) -> None:
        if self.busy or self.drafts is None or self.company is None:
            return
        engine = MatchingEngine(self.config_obj.matching.get("generic_email_domains", []))
        ranked = engine.match(self.company, self.drafts).all_matches
        if not ranked:
            self.show_info("There are no drafts in this Gmail account.")
            return
        chosen = self.ask_pick_draft(ranked)
        if chosen is None:
            return
        rejected = chosen.draft.draft_id in self.rejected_draft_ids
        if chosen.strength not in (STRONG, POSSIBLE) or rejected:
            reason = ("you rejected this draft earlier" if rejected else
                      f"the company name '{self.company}' was not reliably found in it")
            if not self.ask_yes_no(
                    f"This draft does not reliably match: {reason}.\n\n"
                    f"Subject: {chosen.draft.subject or '(no subject)'}\n"
                    f"Recipient: {chosen.draft.recipients_display()}\n\n"
                    "Are you sure this draft belongs to this application?",
                    title="Manual draft selection", warning=True):
                return
            self.rejected_draft_ids.discard(chosen.draft.draft_id)
            self.manual_match = chosen
            log.info("User manually selected non-matching draft %s", chosen.draft.draft_id)
            self._populate_candidates()
            self._set_banner("warn", "Manually selected draft - check recipient and subject carefully before confirming.")
        else:
            self.manual_match = None
            for item, match in self._tree_items.items():
                if match.draft.draft_id == chosen.draft.draft_id:
                    self.tree.selection_set(item)
                    self.tree.see(item)
                    break
            self.selected_match = chosen
            self._show_match_details(chosen)
        self.selected_match = self.manual_match or chosen
        self._refresh_buttons()

    def cancel_operation(self) -> None:
        if self.busy:
            return
        log.info("Operation cancelled by the user - nothing was attached")
        self._reset_workflow()
        self._set_status("Cancelled. Nothing was attached.")

    # ------------------------------------------------------------------
    # Attaching
    # ------------------------------------------------------------------
    def confirm_and_attach(self) -> None:
        if self.busy or self.selected_match is None or self.current_pdf is None or self.gmail is None or not self.company:
            return
        match = self.selected_match
        manual = match is self.manual_match
        pdf = self.current_pdf
        company = self.company
        manager = AttachmentManager(self.gmail, self.db)

        def on_prepared(plan: AttachPlan) -> None:
            if not self.ask_confirm_plan(plan, match, manual):
                log.info("Final confirmation declined - nothing was attached")
                self._set_status("Not confirmed. Nothing was attached.")
                return
            self._execute_plan(manager, plan)

        def on_prepare_error(error: BaseException) -> None:
            if isinstance(error, DuplicateAttachmentError) and error.exact_duplicate:
                if self.ask_yes_no(f"{error}\n\nMark this PDF as processed so it is skipped in future scans?"):
                    manager.mark_already_attached(pdf, company, match.draft)
                    self.refresh_history()
                    self._reset_workflow()
                    self._set_status("PDF marked as already attached.")
                return
            if isinstance(error, DraftChangedError):
                self.show_warning(str(error) + "\n\nThe drafts are read again now.")
                self.load_drafts_and_match()
                return
            if isinstance(error, LocalFileChangedError):
                self.show_error(str(error))
                self._reset_workflow()
                return
            self._handle_error(error)

        self._run_task("Reading the draft and preparing the attachment...",
                       lambda: manager.prepare(pdf, company, match.draft), on_prepared, on_prepare_error)

    def _execute_plan(self, manager: AttachmentManager, plan: AttachPlan) -> None:
        dry_run = self.dry_run_active
        send = self.send_enabled
        if dry_run:
            status = "Dry run: checking (Gmail is not modified)..."
        else:
            status = "Attaching PDF and sending the e-mail..." if send else "Attaching PDF to the draft..."
        self._run_task(status, lambda: manager.execute(plan, dry_run=dry_run, send=send), self._on_attach_result)

    # ------------------------------------------------------------------
    # Automatic checking / sending
    # ------------------------------------------------------------------
    RECONNECT_FIRST_SECONDS = 10.0
    RECONNECT_MAX_SECONDS = 120.0

    def _auto_tick(self) -> None:
        """Runs twice a second while automatic checking is on."""
        try:
            self._maybe_reconnect()
            self._auto_now()
        finally:
            self.after(self.config_obj.watch_interval_ms, self._auto_tick)

    def _maybe_reconnect(self) -> None:
        """Automatic mode: Gmail is not connected although a saved sign-in
        exists -> connect again with it (every 10 s at first, then less
        often, at most every 2 minutes)."""
        if (not self.auto_check_var.get() or self.gmail is not None or self.busy or self._modal_depth
                or self.gmail_state == "connecting" or not self.token_store.exists()):
            return
        now = time.monotonic()
        if now < self._reconnect_at:
            return
        self._reconnect_at = now + self._reconnect_delay
        self._reconnect_delay = min(self._reconnect_delay * 2, self.RECONNECT_MAX_SECONDS)
        log.info("Gmail is not connected - connecting again with the saved sign-in")
        self.connect_gmail(interactive=False)

    def _auto_now(self) -> None:
        """One automatic check, if nothing else is going on."""
        if (self.auto_check_var.get() and not self.busy and not self._auto_running and not self._bulk_active
                and self._modal_depth == 0 and self.gmail is not None and self.current_pdf is None):
            folder = Path(self.folder_var.get())
            if folder.is_dir():
                if self.send_enabled:
                    self._auto_run(folder)
                else:
                    self._auto_offer(folder)

    def _get_auto_sender(self) -> AutoSender:
        if self._auto_sender is None or self._auto_sender.gmail is not self.gmail:
            self._auto_sender = AutoSender(self.gmail, self.db, self.config_obj.data)
        return self._auto_sender

    def _run_quiet(self, fn: Callable[[], Any], on_success: Callable[[Any], None]) -> None:
        """Background task without status text / progress bar / disabled
        buttons (the automatic check runs every few seconds)."""
        self._auto_running = True

        def done(future: Future) -> None:
            self._auto_running = False
            error = future.exception()
            if error is not None:
                log.warning("Automatic check failed: %s", error)
                return
            on_success(future.result())

        self.worker.submit(fn, done)

    def _auto_run(self, folder: Path) -> None:
        """Fully automatic: latest PDF -> matching draft -> attach and send."""
        sender = self._get_auto_sender()
        dry_run = self.dry_run_active
        self._run_quiet(lambda: sender.run_once(folder, dry_run=dry_run), self._on_auto_result)

    def _auto_offer(self, folder: Path) -> None:
        """Semi-automatic (sending off): show a new latest PDF for confirmation."""
        sender = self._get_auto_sender()
        scanner = self._make_scanner()
        seen = set(self._auto_seen)

        def task() -> PdfFile | None:
            latest = sender.latest_pdf(folder)
            if latest is None:
                return None
            path, st = latest
            sha = sender._sha(path, st)
            if sha in seen or self.db.find_blocking_record(sha) is not None:
                return None
            try:
                return scanner.check_single(path)
            except ScanError:
                return None  # still being written etc. - next tick

        def done(pdf: PdfFile | None) -> None:
            if pdf is None or self.current_pdf is not None or self.busy:
                return
            self._auto_seen.add(pdf.sha256)
            log.info("Automatic check found %s", pdf.name)
            self._select_pdf(pdf, ["Found automatically."], auto=True)

        self._run_quiet(task, done)

    def _on_auto_result(self, result: AutoResult) -> None:
        if result.kind in (SENT, DRY_RUN, PROBLEM):
            self.refresh_history()
            log.info("Automatic result: %s", result.message)
        if result.kind == SENT:
            self._last_sent = result
            if self.config_obj.data.get("play_sound", True):
                play_success_sound(fallback=self.bell)
        elif result.kind == PROBLEM:
            self._last_problem = result
        elif result.kind == AUTH:
            self._set_gmail_state("expired")
        self._show_watch_status(result)
        if result.details.get("more") and result.kind in (SENT, DRY_RUN, PROBLEM):
            self.after(10, self._auto_now)     # batch: the next PDF right away
        elif result.kind == WAITING and result.details.get("soon"):
            # A PDF is just being saved: look again the moment it is old enough.
            delay = int(result.details["soon"] * 1000) + 20
            if delay < self.config_obj.watch_interval_ms:
                self.after(delay, self._auto_now)

    def _show_watch_status(self, result: AutoResult | None = None) -> None:
        if self.current_pdf is not None or not self.auto_check_var.get():
            return  # a manual check is in progress - do not overwrite it
        if result is not None:
            self._auto_last = result
        result = self._auto_last
        interval = f"{self.config_obj.watch_interval_ms / 1000:g}"
        if not self.send_enabled:
            mode = "a new latest PDF is shown here for you to confirm"
        elif self.config_obj.data.get("auto_batch", True):
            mode = "every new PDF is attached and SENT automatically when it fits its draft"
        else:
            mode = "the latest PDF is attached and SENT automatically when it fits a draft"
        if self.dry_run_active and self.send_enabled:
            mode += " (DRY-RUN: nothing is really sent)"
        lines = [f"Watching the folder every {interval} s - {mode}."]
        kind = "info"
        if self.gmail is None and self.gmail_state != "connecting":
            kind = "warn"
            if self.token_store.exists():
                lines.append("Gmail is not connected - connecting again automatically...")
            else:
                lines.append("Gmail sign-in needed: click 'Connect Gmail' (the saved sign-in expired "
                             "or was removed).")
        if result is not None and self.send_enabled:
            if result.kind == WAITING:
                when = (datetime.now() + timedelta(seconds=result.retry_in)).strftime("%H:%M:%S")
                lines.append(f"Latest PDF {result.pdf_name}: {result.message} (next check {when}).")
            elif result.kind == IDLE:
                lines.append(result.message)
            elif result.kind == AUTH:
                kind = "stop"
                lines.append(f"Paused: {result.message}")
        if self._last_problem is not None:
            kind = "warn" if kind == "info" else kind
            lines.append(f"Needs your attention: {self._last_problem.message}")
        if self._last_sent is not None:
            if kind == "info" and (result is None or result.kind == SENT):
                kind = "ok"
            lines.append(f"Last sent: {self._last_sent.message}")
        text = "\n".join(lines)
        if text != self._watch_text:
            self._watch_text = text
            self._set_banner(kind, text)
            self._set_status("Watching for new PDFs...")

    def _auto_send_blocker(self) -> str | None:  # pragma: no cover - kept for compatibility
        return None

    def _draw_attention(self) -> None:
        try:
            self.deiconify()
            self.lift()
            self.attributes("-topmost", True)
            self.after(400, lambda: self.attributes("-topmost", False))
            self.bell()
        except tk.TclError:
            pass

    def _continue_automatically(self) -> None:
        """Semi-automatic mode: a new PDF was matched - bring the window up."""
        self._draw_attention()

    def _on_attach_result(self, result: AttachResult) -> None:
        self.last_result = result
        auto = self._auto_flow
        self.refresh_history()
        self._set_status(result.message.splitlines()[0])
        if result.status == STATUS_SUCCESS and result.send_status in (None, SEND_SENT):
            if not auto:
                self.show_info(result.message, title="Sent" if result.sent else "Attached")
            self._reset_workflow(keep_status=True)
            next_step = ("The next new PDF is picked up automatically." if self.auto_check_var.get()
                         else "Click 'Scan for newest PDF' for the next application.")
            self._set_banner("ok", result.message + "\n\n" + next_step)
        elif result.status == STATUS_SUCCESS:
            # Attached, but sending failed or its outcome is unclear.
            self.show_warning(result.message, title="E-mail not sent" if result.send_status == SEND_FAILED
                              else "Please check your Sent folder")
            self._reset_workflow(keep_status=True)
            self._set_banner("warn", result.message)
        elif result.status == STATUS_DRY_RUN:
            if auto:
                self._reset_workflow(keep_status=True)  # keep watching for the next PDF
            else:
                self.show_info(result.message + "\n\nTo attach for real, switch off dry-run mode and "
                               "confirm again.", title="Dry run")
            self._set_banner("info", result.message)
        elif result.status == STATUS_UNVERIFIED:
            self.show_warning(result.message, title="Please check the draft")
            self._reset_workflow(keep_status=True)
            self._set_banner("warn", result.message)
        else:
            self.show_error(result.message, title="Not attached")
            self._set_banner("stop", result.message)

    # ------------------------------------------------------------------
    # History
    # ------------------------------------------------------------------
    def refresh_history(self) -> None:
        try:
            records = self.db.list_history(include_dry_runs=bool(self.show_dry_runs_var.get()))
        except Exception as exc:
            log.error("Could not read history: %s", exc)
            return
        previous = self._selected_history_record()
        self.history_tree.delete(*self.history_tree.get_children())
        self._history_items = {}
        reselect = None
        for record in records:
            item = self.history_tree.insert("", "end", values=(
                record.local_time(fmt="%Y-%m-%d %H:%M"), record.status_label, record.pdf_filename,
                record.company_name or "",
                record.draft_subject or "", record.draft_recipients or "", record.draft_id or "",
            ), tags=(record.status,))
            self._history_items[item] = record
            if previous is not None and record.id == previous.id:
                reselect = item
        children = self.history_tree.get_children()
        if reselect is None and children:
            reselect = children[0]  # show the details of the newest entry
        if reselect is not None:
            self.history_tree.selection_set(reselect)
        self._on_history_select()

    def _selected_history_record(self) -> HistoryRecord | None:
        selection = self.history_tree.selection()
        return self._history_items.get(selection[0]) if selection else None

    def _on_history_select(self, _event: Any = None) -> None:
        record = self._selected_history_record()
        resolvable = record is not None and record.status in INCOMPLETE_STATUSES
        self.mark_success_button.state(["!disabled"] if resolvable else ["disabled"])
        self.mark_failed_button.state(["!disabled"] if resolvable else ["disabled"])
        text = ""
        if record is not None:
            text = (f"Status: {record.status_label}\nPDF: {record.pdf_filename}\nPath: {record.pdf_path}\n"
                    f"SHA-256: {record.sha256}\nCompany: {record.company_name or ''}\n"
                    f"Draft: {record.draft_id or ''}  Subject: {record.draft_subject or ''}\n"
                    f"Recipient: {record.draft_recipients or ''}\n"
                    f"Started: {record.local_time('started_at')}  Finished: {record.local_time('finished_at')}\n"
                    f"Details: {record.error_message or ''}")
        self.history_details.configure(state="normal")
        self.history_details.delete("1.0", "end")
        self.history_details.insert("1.0", text)
        self.history_details.configure(state="disabled")

    def _resolve_selected(self, status: str) -> None:
        record = self._selected_history_record()
        if record is None or record.status not in INCOMPLETE_STATUSES:
            return
        if status == STATUS_SUCCESS:
            question = (f"Did you check in Gmail that '{record.pdf_filename}' IS attached to the draft "
                        f"'{record.draft_subject}'?\n\nThe PDF will then be treated as processed.")
            note = "Marked as attached by the user after checking Gmail."
        else:
            question = (f"Did you check in Gmail that '{record.pdf_filename}' is NOT attached to the draft "
                        f"'{record.draft_subject}'?\n\nThe PDF can then be processed again.")
            note = "Marked as not attached by the user after checking Gmail."
        if not self.ask_yes_no(question):
            return
        self.db.resolve_manually(record.id, status, note)
        self.refresh_history()

    # ------------------------------------------------------------------
    # Misc
    # ------------------------------------------------------------------
    def _show_help(self) -> None:
        self.show_info(
            "1. Write your cover letter as a Gmail draft (recipient + subject).\n"
            "2. Save the application PDF in the Bewerbungen folder, named like\n"
            "   Amine_Haouam_Ausbildung_Elektroniker_<Company>.pdf or\n"
            "   Amine_Haouam_Ausbildung_Gastronomie_<Company>.pdf (also Hotelfachfrau, Koch,\n"
            "   Fachkraft_fuer_Restaurants_und_Veranstaltungsgastronomie, ...)\n"
            "3. Click 'Scan for newest PDF'. The newest unprocessed PDF is selected and the company "
            "name is read from the file name.\n"
            "4. The app searches your drafts for the company (subject, recipients, text).\n"
            "5. Review the proposed draft and confirm.\n\n"
            "Automatic checking: new PDFs are picked up without clicking Scan.\n"
            "Automatic sending (optional): if exactly one draft clearly matches, the PDF is attached "
            "and the e-mail is sent without asking. Unclear matches always wait for you.\n\n"
            "Dry-run mode shows what would happen without changing Gmail or sending anything.",
            title="How it works")

    def _show_about(self) -> None:
        self.show_info(
            f"{APP_NAME} {APP_VERSION}\n\nLocal, free tool that attaches application PDFs to existing "
            "Gmail drafts using the official Gmail API.\n\nIt sends e-mails only if you enable sending, never deletes drafts "
            f"and never modifies your PDF files.\n\nData folder:\n{self.paths.root}",
            title="About")

    def _update_app(self) -> None:
        import updater
        self.configure(cursor="watch")
        self.update_idletasks()
        try:
            info = updater.check()
        finally:
            self.configure(cursor="")
        if info["offline"]:
            self.show_info("GitHub could not be reached. Check the internet connection.", title="Update")
        elif not info["available"]:
            self.show_info(f"You have the newest version ({APP_VERSION}).", title="Update")
        elif not info["can"]:
            self.show_info(f"Version {info['latest']} is ready.\n\n{info['why']}", title="Update")
        elif self.busy:
            self.show_info("Something is still running. Update when it has finished.", title="Update")
        elif self.ask_yes_no(f"Update from {APP_VERSION} to {info['latest']}?\n\nThe app closes, a small window installs "
                             "the new version (about a minute) and the app opens again. Settings, lists, letters "
                             "and the Gmail sign-in stay."):
            updater.start_update()
            self._on_close()

    def _on_close(self) -> None:
        if self.busy and not self.ask_yes_no(
                "An operation is still running. If you quit now, it will be checked the next time you "
                "connect Gmail.\n\nQuit anyway?", warning=True):
            return
        logging.getLogger().removeHandler(self._log_handler)
        self.worker.shutdown()
        self.destroy()

    # Test helper ---------------------------------------------------------
    def wait_until_idle(self, timeout: float = 10.0) -> None:
        """Pump the Tk event loop until no background task is pending."""
        import time
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.update()
            if not self.busy and self.worker.pending == 0:
                self.update()
                return
            time.sleep(0.01)
        raise TimeoutError("Background task did not finish in time")
