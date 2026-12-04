"""
jobfinder_gui.py - Window of the Ausbildung Job Finder.

The browser work runs on one background thread (Playwright needs all calls
on the same thread); results come back to the Tk thread through a queue.
"""

from __future__ import annotations

import json
import logging
import os
import queue
import sys
import threading
import tkinter as tk
import webbrowser
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Any, Callable

from alert_sound import play_attention, play_done
from ba_browser import (BrowserNotAvailable, BrowserSession, RunEvents, RunSettings, SearchPageError,
                        StopRequested, run)
from ba_parser import DEFAULT_PROFILE, KNOWN_SPECIALTIES, OTHER_SPECIALTY, PROFILES, Job, parse_links, profile
from contact_check import check_jobs
from jobfinder_db import JobStore
from jobfinder_import import FILE_TYPES, read_files

log = logging.getLogger(__name__)

APP_NAME = "Ausbildung Job Finder"
APP_VERSION = "1.0.0"

C = {
    "bg": "#f3f5f8", "card": "#ffffff", "border": "#d8dee8", "text": "#1f2933", "muted": "#5f6b7a",
    "header": "#14532d", "header_sub": "#c9e8d2", "accent": "#2563eb", "accent_active": "#1d4ed8",
    "danger": "#b91c1c", "warn_bg": "#fff3dc", "warn_fg": "#7a4500", "info_bg": "#e8f0fe",
    "info_fg": "#1e3a8a", "disabled_bg": "#e5e9f0", "disabled_fg": "#98a2b3",
}
STATUS_TEXT = {
    "ok": "Kontakt ✓", "none": "kein Kontakt angegeben", "external": "Bewerbung über Partnerseite",
    "captcha-skipped": "Sicherheitsabfrage offen", "error": "Fehler beim Lesen", "": "",
}
RADIUS_CHOICES = ["ganz Deutschland", "10 km", "25 km", "50 km", "100 km", "200 km"]

DEFAULT_SETTINGS: dict[str, Any] = {
    "wo": "", "umkreis": "50 km", "max_jobs": 30, "want_contact": True, "skip_known": True,
    "specialties": KNOWN_SPECIALTIES + [OTHER_SPECIALTY], "links": "", "filter_elektroniker": True,
    "resume_pages": {},
    "profile": DEFAULT_PROFILE,     # what is searched (see ba_parser.PROFILES)     # search URL -> result page where the last run stopped
}
MAX_JOBS_LIMIT = 10000


def data_dir() -> Path:
    override = os.environ.get("JOBFINDER_HOME")
    if override:
        base = Path(override)
    elif sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "BewerbungJobFinder"
    else:
        base = Path.home() / ".local" / "share" / "BewerbungJobFinder"
    base.mkdir(parents=True, exist_ok=True)
    return base


def load_settings(path: Path) -> dict[str, Any]:
    settings = dict(DEFAULT_SETTINGS)
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            settings.update({k: v for k, v in loaded.items() if k in DEFAULT_SETTINGS})
    except (OSError, ValueError):
        pass
    return settings


def _n(number: int) -> str:
    return f"{number:,}".replace(",", ".")


def import_report(result, counts: dict[str, int]) -> str:
    """Summary of an import for the user."""
    lines = [f"{_n(result.files)} Datei(en) gelesen, {_n(result.rows)} Stellen-Zeilen."]
    if result.jobs:
        lines.append(f"{_n(len(result.jobs))} verschiedene Stellen"
                     + (f" ({_n(result.duplicates)} Zeilen waren doppelt)." if result.duplicates else "."))
        lines.append(f"Neu in der Liste: {_n(counts['new'])}, ergänzt: {_n(counts['updated'])}, "
                     f"schon vorhanden: {_n(counts['unchanged'])}.")
        lines.append(f"{_n(result.complete)} davon sind fertig gelesen – die Suche überspringt sie "
                     "und öffnet sie nicht noch einmal.")
    if result.unreadable:
        lines.append(f"{_n(result.unreadable)} Zeilen ohne Referenznummer/Link wurden übersprungen.")
    if result.errors:
        lines.append("")
        lines.append("Nicht gelesen:")
        lines.extend(f"• {error}" for error in result.errors)
    return "\n".join(lines)


def job_summary(job: Job) -> str:
    """Everything known about a job, as readable text (details pane)."""
    def line(label: str, value: Any) -> str | None:
        if isinstance(value, list):
            value = ", ".join(str(v) for v in value)
        return f"{label}: {value}" if value else None

    address = ", ".join(x for x in (job.street, f"{job.plz} {job.ort}".strip()) if x)
    person = job.contact_person + (f" – {job.contact_position}" if job.contact_position else "")
    blocks: list[tuple[str, list]] = [
        ("", [job.title, job.company]),
        ("KONTAKT", [line("Ansprechpartner", person), line("E-Mail", job.emails),
                     line("E-Mail gefunden in", job.email_source),
                     line("Website-Prüfung", f"{job.check_status} - {job.check_note}" if job.check_status else ""),
                     line("Empfohlene E-Mail", job.recommended_email),
                     line("E-Mails auf Website", job.website_emails), ", ".join(job.phones),
                     line("Kontaktadresse", job.contact_address), line("Firmenwebsite", job.homepage),
                     line("Bewerbung", job.application_methods), line("Online-Bewerbung", job.application_url),
                     line("Bewerbung über Partnerseite", job.external_url),
                     line("Geforderte Unterlagen", job.required_documents)]),
        ("STELLE", [line("Beruf", job.beruf), line("Arbeitsort", address),
                    line("Weitere Arbeitsorte", job.locations[1:]), line("Beginn", job.start),
                    line("Ausbildungsvergütung", job.pay_text() or job.pay_note),
                    line("Arbeitszeit", job.working_time), line("Vertragsdauer", job.contract),
                    line("Schulabschluss", job.education), line("Veröffentlicht", job.published),
                    line("Chiffre", job.chiffre), line("Referenznummer", job.refnr)]),
        ("ARBEITGEBER", [line("Betriebsgröße", job.company_size), line("Gegründet", job.founded),
                         line("Hauptsitz", job.headquarters), line("Vorteile", job.benefits),
                         line("Kontakt im Profil", job.employer_contact), line("Weitere Links", job.other_links),
                         line("Social Media", job.social_links), job.employer_description]),
        ("STELLENBESCHREIBUNG", [job.description.strip(" \n\t-")]),
        ("", [job.url]),
    ]
    out: list[str] = []
    for heading, items in blocks:
        content = [x for x in items if x]
        if content:
            if heading:
                out.append(heading)
            out.extend(content)
            out.append("")
    return "\n".join(out).strip()


def _style(root: tk.Tk) -> None:
    import tkinter.font as tkfont
    family = "Segoe UI" if sys.platform == "win32" else "DejaVu Sans"
    if family not in tkfont.families(root):
        family = tkfont.nametofont("TkDefaultFont").actual("family")
    for name in ("TkDefaultFont", "TkTextFont", "TkHeadingFont", "TkMenuFont"):
        tkfont.nametofont(name).configure(family=family, size=10)
    s = ttk.Style(root)
    s.theme_use("clam")
    root.configure(background=C["bg"])
    s.configure(".", background=C["bg"], foreground=C["text"], font=(family, 10))
    s.configure("Card.TLabelframe", background=C["card"], bordercolor=C["border"], relief="solid", padding=(12, 8))
    s.configure("Card.TLabelframe.Label", background=C["card"], foreground=C["header"], font=(family, 11, "bold"))
    s.configure("Card.TFrame", background=C["card"])
    s.configure("Card.TLabel", background=C["card"])
    s.configure("Card.TCheckbutton", background=C["card"])
    s.map("Card.TCheckbutton", background=[("active", C["card"])])
    s.configure("Header.TFrame", background=C["header"])
    s.configure("Title.TLabel", background=C["header"], foreground="#ffffff", font=(family, 16, "bold"))
    s.configure("Sub.TLabel", background=C["header"], foreground=C["header_sub"])
    s.configure("TButton", padding=(12, 6), background="#ffffff", bordercolor=C["border"])
    s.map("TButton", background=[("disabled", C["disabled_bg"]), ("active", "#eef2f7")],
          foreground=[("disabled", C["disabled_fg"])])
    for name, base, active in (("Accent", C["accent"], C["accent_active"]), ("Danger", C["danger"], "#991b1b")):
        s.configure(f"{name}.TButton", background=base, foreground="#ffffff", bordercolor=base,
                    font=(family, 10, "bold"))
        s.map(f"{name}.TButton", background=[("disabled", C["disabled_bg"]), ("active", active)],
              foreground=[("disabled", C["disabled_fg"])])
    s.configure("Info.TLabel", background=C["info_bg"], foreground=C["info_fg"], padding=(10, 7))
    s.configure("Warn.TLabel", background=C["warn_bg"], foreground=C["warn_fg"], padding=(10, 7),
                font=(family, 10, "bold"))
    s.configure("Treeview", rowheight=24)
    s.configure("Treeview.Heading", font=(family, 10, "bold"))
    s.map("Treeview", background=[("selected", "#dbe7fd")], foreground=[("selected", C["text"])])


class CaptchaAlert(tk.Toplevel):
    """Always-on-top notice while the user solves the Sicherheitsabfrage."""

    def __init__(self, parent: "JobFinderApp", job: Job):
        super().__init__(parent)
        self.title("Sicherheitsabfrage")
        self.configure(background=C["card"])
        self.attributes("-topmost", True)
        self.resizable(False, False)
        frame = ttk.Frame(self, style="Card.TFrame", padding=18)
        frame.pack(fill="both", expand=True)
        heading = "Bitte Sicherheitsabfrage lösen"
        text = (f"Für die Kontaktdaten von „{job.company}“ (Ansprechpartner, E-Mail, Telefon) fragt die "
                "Jobsuche nach den Zeichen aus dem Bild.\n\nDas Browserfenster ist jetzt vorne: Zeichen "
                "eingeben und „Absenden“ klicken. Danach geht es automatisch weiter.")
        skip = "Diese Stelle ohne Kontaktdaten überspringen"
        ttk.Label(frame, text=heading, style="Card.TLabel", font=("", 13, "bold")).pack(anchor="w")
        ttk.Label(frame, style="Card.TLabel", wraplength=420, justify="left", text=text).pack(
            anchor="w", pady=(8, 12))
        buttons = ttk.Frame(frame, style="Card.TFrame")
        buttons.pack(fill="x")
        ttk.Button(buttons, text=skip, command=parent.skip_captcha).pack(side="right")
        self.protocol("WM_DELETE_WINDOW", parent.skip_captcha)
        # Bottom-right corner of the screen, away from the captcha in the browser.
        self.update_idletasks()
        x = self.winfo_screenwidth() - self.winfo_reqwidth() - 30
        y = self.winfo_screenheight() - self.winfo_reqheight() - 90
        self.geometry(f"+{max(0, x)}+{max(0, y)}")


class JobFinderApp(tk.Tk):
    POLL_MS = 80

    def __init__(self, home: Path | None = None, *, browser_options: dict | None = None,
                 alert: Callable[[Callable], None] = play_attention,
                 done_sound: Callable[[Callable], None] = play_done):
        super().__init__()
        self.home = home or data_dir()
        self.settings_path = self.home / "settings.json"
        self.settings = load_settings(self.settings_path)
        self.store = JobStore(self.home / "jobs.sqlite3")
        self.browser_options = browser_options or {}
        self.alert_sound, self.done_sound = alert, done_sound
        self.events: "queue.Queue[tuple]" = queue.Queue()
        self.stop_event = threading.Event()
        self.skip_event = threading.Event()
        self.worker: threading.Thread | None = None
        self.captcha_window: CaptchaAlert | None = None
        self._captcha_repeat: str | None = None
        self._items: dict[str, Job] = {}
        self._rows: dict[str, str] = {}      # refnr -> tree item
        self.last_summary: dict | None = None

        self.title(f"{APP_NAME} {APP_VERSION}")
        self.geometry("1320x860")
        self.minsize(1000, 680)
        _style(self)
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self._build()
        self._on_profile()
        self.reload_results()
        self.after(self.POLL_MS, self._poll)

    # -- layout ---------------------------------------------------------------
    def _build(self) -> None:
        header = ttk.Frame(self, style="Header.TFrame", padding=(20, 12))
        header.pack(fill="x")
        ttk.Label(header, text=APP_NAME, style="Title.TLabel").pack(anchor="w")
        self.subtitle = ttk.Label(header, style="Sub.TLabel")
        self.subtitle.pack(anchor="w")

        self.status = ttk.Label(self, text="Bereit.", style="Info.TLabel")
        self.status.pack(fill="x", side="bottom")

        body = ttk.Frame(self, padding=(12, 10))
        body.pack(fill="both", expand=True)
        body.columnconfigure(1, weight=1)
        body.rowconfigure(1, weight=1)

        # Search settings
        search = ttk.Labelframe(body, text="Suche", style="Card.TLabelframe")
        search.grid(row=0, column=0, sticky="nsew", padx=(0, 10))
        self.wo_var = tk.StringVar(value=self.settings["wo"])
        self.radius_var = tk.StringVar(value=self.settings["umkreis"])
        self.max_var = tk.IntVar(value=int(self.settings["max_jobs"]))
        self.contact_var = tk.BooleanVar(value=bool(self.settings["want_contact"]))
        self.skip_var = tk.BooleanVar(value=bool(self.settings["skip_known"]))
        labels = {key: value[0] for key, value in PROFILES.items()}
        self.profile_var = tk.StringVar(value=labels.get(self.settings.get("profile"), labels[DEFAULT_PROFILE]))
        self._profile_keys = {label: key for key, label in labels.items()}
        profile_box = ttk.Combobox(search, textvariable=self.profile_var, values=list(labels.values()),
                                   state="readonly", width=30)
        profile_box.bind("<<ComboboxSelected>>", lambda _e: self._on_profile())
        rows = [("Suche nach:", profile_box),
                ("Ort / PLZ (leer = ganz Deutschland):", ttk.Entry(search, textvariable=self.wo_var, width=26)),
                ("Umkreis:", ttk.Combobox(search, textvariable=self.radius_var, values=RADIUS_CHOICES,
                                          state="readonly", width=24)),
                ("Max. Stellen pro Suchlauf:", ttk.Spinbox(search, from_=1, to=MAX_JOBS_LIMIT, textvariable=self.max_var,
                                                         width=8))]
        for row, (label, widget) in enumerate(rows):
            ttk.Label(search, text=label, style="Card.TLabel").grid(row=row * 2, column=0, sticky="w")
            widget.grid(row=row * 2 + 1, column=0, sticky="w", pady=(0, 8))
        ttk.Checkbutton(search, text="Kontaktdaten abrufen\n(manchmal mit Sicherheitsabfrage)",
                        variable=self.contact_var, style="Card.TCheckbutton").grid(row=8, column=0, sticky="w")
        ttk.Checkbutton(search, text="Bereits gesammelte Stellen überspringen",
                        variable=self.skip_var, style="Card.TCheckbutton").grid(row=10, column=0, sticky="w",
                                                                                  pady=(4, 10))
        self.start_button = ttk.Button(search, text="Suche starten", style="Accent.TButton", command=self.start)
        self.start_button.grid(row=11, column=0, sticky="ew")
        self.stop_button = ttk.Button(search, text="Stopp", style="Danger.TButton", command=self.stop)
        self.stop_button.grid(row=13, column=0, sticky="ew", pady=(6, 0))
        self.stop_button.state(["disabled"])

        # Specialties
        spec = ttk.Labelframe(body, text="Fachrichtungen (Beruf: Elektroniker/in)", style="Card.TLabelframe")
        spec.grid(row=0, column=1, sticky="nsew")
        self.spec_vars: dict[str, tk.BooleanVar] = {}
        self.spec_checks: dict[str, ttk.Checkbutton] = {}
        selected = set(self.settings["specialties"])
        for index, name in enumerate(KNOWN_SPECIALTIES + [OTHER_SPECIALTY]):
            var = tk.BooleanVar(value=name in selected)
            label = "Andere / ohne Fachrichtung" if name == OTHER_SPECIALTY else name
            check = ttk.Checkbutton(spec, text=label, variable=var, style="Card.TCheckbutton")
            check.grid(row=index // 3, column=index % 3, sticky="w", padx=(0, 10), pady=1)
            self.spec_vars[name], self.spec_checks[name] = var, check
        links = ttk.Frame(spec, style="Card.TFrame")
        links.grid(row=5, column=0, columnspan=3, sticky="w", pady=(8, 0))
        ttk.Button(links, text="Alle", command=lambda: self._set_specs(True)).pack(side="left")
        ttk.Button(links, text="Keine", command=lambda: self._set_specs(False)).pack(side="left", padx=(6, 0))
        ttk.Label(links, style="Card.TLabel", foreground=C["muted"],
                  text="  Nicht enthalten: IT-System-Elektroniker/in, Industrieelektriker/in u. ä.").pack(side="left")
        self.filter_var = tk.BooleanVar(value=bool(self.settings["filter_elektroniker"]))
        ttk.Checkbutton(spec, text="Nur Elektroniker/in der gewählten Fachrichtungen übernehmen",
                        variable=self.filter_var, style="Card.TCheckbutton").grid(
            row=6, column=0, columnspan=3, sticky="w", pady=(6, 0))

        # The user's own Jobsuche links
        ttk.Label(spec, style="Card.TLabel", wraplength=760, justify="left", text=(
            "Eigene Links aus der Jobsuche (optional, einer pro Zeile) – z. B. die Suche nach einer "
            "Fachrichtung oder einzelne Stellen. Mit Links werden Ort/Umkreis links nicht verwendet:")).grid(
            row=7, column=0, columnspan=3, sticky="w", pady=(10, 2))
        link_frame = ttk.Frame(spec, style="Card.TFrame")
        link_frame.grid(row=8, column=0, columnspan=3, sticky="ew")
        link_frame.columnconfigure(0, weight=1)
        self.links_text = tk.Text(link_frame, height=3, width=40, wrap="none", relief="solid", borderwidth=1,
                                  background="#ffffff", font=("", 9))
        self.links_text.grid(row=0, column=0, sticky="nsew")
        self.links_text.insert("1.0", self.settings.get("links", ""))
        link_buttons = ttk.Frame(link_frame, style="Card.TFrame")
        link_buttons.grid(row=0, column=1, sticky="n", padx=(6, 0))
        ttk.Button(link_buttons, text="Einfügen", command=self._paste_link).pack(fill="x")
        ttk.Button(link_buttons, text="Leeren",
                   command=lambda: self.links_text.delete("1.0", "end")).pack(fill="x", pady=(4, 0))

        # Results
        results = ttk.Labelframe(body, text="Gefundene Stellen", style="Card.TLabelframe")
        results.grid(row=1, column=0, columnspan=2, sticky="nsew", pady=(10, 0))
        results.columnconfigure(0, weight=3)
        results.columnconfigure(2, weight=2)
        results.rowconfigure(1, weight=1)
        toolbar = ttk.Frame(results, style="Card.TFrame")
        toolbar.grid(row=0, column=0, columnspan=3, sticky="ew", pady=(0, 6))
        ttk.Button(toolbar, text="Stelle im Browser öffnen", command=self.open_selected).pack(side="left")
        ttk.Button(toolbar, text="E-Mail kopieren", command=self.copy_email).pack(side="left", padx=(6, 0))
        ttk.Button(toolbar, text="Als Excel/CSV speichern", command=self.export).pack(side="left", padx=(6, 0))
        ttk.Button(toolbar, text="Listen importieren",
                   command=self.import_files).pack(side="left", padx=(6, 0))
        self.check_button = ttk.Button(toolbar, text="Kontakte prüfen (Website)", command=self.check_contacts)
        self.check_button.pack(side="left", padx=(6, 0))
        ttk.Button(toolbar, text="Liste leeren", command=self.clear).pack(side="right")
        self.count_label = ttk.Label(toolbar, style="Card.TLabel", foreground=C["muted"])
        self.count_label.pack(side="right", padx=10)
        columns = (("found", "Gefunden", 112), ("specialty", "Fachrichtung", 110), ("company", "Firma", 150),
                   ("ort", "Ort", 85), ("person", "Ansprechpartner", 120), ("email", "E-Mail", 160),
                   ("status", "Kontakt", 95), ("check", "Website-Prüfung", 105))
        self.tree = ttk.Treeview(results, columns=[c[0] for c in columns], show="headings", selectmode="browse")
        for key, title, width in columns:
            self.tree.heading(key, text=title, anchor="w")
            self.tree.column(key, width=width, anchor="w", stretch=key in ("company", "email"))
        self.tree.tag_configure("captcha", foreground="#9a3412")
        self.tree.tag_configure("new", background="#f0fdf4")
        scroll = ttk.Scrollbar(results, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.grid(row=1, column=0, sticky="nsew")
        scroll.grid(row=1, column=1, sticky="ns")
        self.tree.bind("<<TreeviewSelect>>", lambda _e: self._show_details())
        self.tree.bind("<Double-1>", lambda _e: self.open_selected())
        self.details = tk.Text(results, width=40, wrap="word", relief="flat", background="#fbfcfe",
                               padx=10, pady=8)
        self.details.grid(row=1, column=2, sticky="nsew", padx=(10, 0))
        self.details.configure(state="disabled")

    def _paste_link(self) -> None:
        try:
            text = self.clipboard_get().strip()
        except tk.TclError:
            return
        if text:
            current = self.links_text.get("1.0", "end").strip()
            self.links_text.insert("end", ("\n" if current else "") + text)

    def _profile_key(self) -> str:
        return self._profile_keys.get(self.profile_var.get(), DEFAULT_PROFILE)

    def _on_profile(self) -> None:
        """Elektroniker (Ausbildung or jobs): specialties apply; Pflege: none."""
        label, area, _words, _matcher, specialties = profile(self._profile_key())
        for check in self.spec_checks.values():
            check.state(["!disabled"] if specialties else ["disabled"])
        kind = "Jobs" if area == "jobs" else "Ausbildung"
        self.subtitle.configure(text=f"{label} · Jobsuche der Bundesagentur für Arbeit · {kind}")

    # -- contact check against the company website -------------------------
    def check_contacts(self) -> None:
        """Compare e-mail and Ansprechpartner of every job not checked yet
        with the company's own website (in the background)."""
        if self.worker and self.worker.is_alive():
            messagebox.showinfo(APP_NAME, "Bitte zuerst die Suche stoppen.", parent=self)
            return
        jobs = [job for job, _ in self.store.all() if not job.check_status]
        if not jobs:
            self._set_status("Alle Stellen sind schon geprüft.")
            return
        self.stop_event.clear()
        self.start_button.state(["disabled"])
        self.check_button.state(["disabled"])
        self.stop_button.state(["!disabled"])
        self._set_status(f"Prüfe {len(jobs)} Stellen auf den Firmenwebsites...")

        def work() -> None:
            try:
                count = check_jobs(jobs, self.store.save, stop=self.stop_event,
                                   progress=lambda n, total, job: (self._post("checked", job),
                                                                   self._post("status", f"Geprüft {n}/{total}: {job.company}")))
                self._post("check_done", count)
            except Exception as exc:
                log.exception("Contact check failed")
                self._post("check_done", -1, str(exc))

        self.worker = threading.Thread(target=work, daemon=True, name="contact-check")
        self.worker.start()

    def _on_checked(self, job: Job) -> None:
        self._show_job(job)

    def _on_check_done(self, count: int, error: str = "") -> None:
        self.start_button.state(["!disabled"])
        self.check_button.state(["!disabled"])
        self.stop_button.state(["disabled"])
        if error:
            self._set_status(f"Prüfung abgebrochen: {error}", warn=True)
            return
        jobs = [job for job, _ in self.store.all() if job.check_status]
        counts: dict[str, int] = {}
        for job in jobs:
            counts[job.check_status] = counts.get(job.check_status, 0) + 1
        summary = ", ".join(f"{n} {status}" for status, n in sorted(counts.items(), key=lambda kv: -kv[1]))
        self._set_status(f"Website-Prüfung fertig ({count} geprüft): {summary}.")

    def _set_specs(self, value: bool) -> None:
        for var in self.spec_vars.values():
            var.set(value)

    def _set_status(self, text: str, warn: bool = False) -> None:
        self.status.configure(text=text, style="Warn.TLabel" if warn else "Info.TLabel")

    # -- results --------------------------------------------------------------
    def reload_results(self, highlight: set[str] | None = None) -> None:
        self.tree.delete(*self.tree.get_children())
        self._items, self._rows = {}, {}
        jobs = self.store.all()
        for job, first_seen in jobs:
            self._insert(job, first_seen, new=bool(highlight and job.refnr in highlight))
        self._update_count()

    def _update_count(self) -> None:
        self.count_label.configure(text=f"{len(self._rows):,} Stellen gespeichert".replace(",", "."))

    @staticmethod
    def _row(job: Job, first_seen: str, new: bool) -> tuple[tuple, list[str]]:
        tags = []
        if job.contact_status == "captcha-skipped":
            tags.append("captcha")
        if new:
            tags.append("new")
        values = (first_seen.replace("T", " ")[:16], job.specialty or "–", job.company, job.ort,
                  job.contact_person, job.recommended_email or ", ".join(job.emails),
                  STATUS_TEXT.get(job.contact_status, job.contact_status), job.check_status)
        return values, tags

    def _insert(self, job: Job, first_seen: str, new: bool = False, index: int | str = "end") -> None:
        values, tags = self._row(job, first_seen, new)
        item = self.tree.insert("", index, values=values, tags=tags)
        self._items[item] = job
        self._rows[job.refnr] = item

    def _show_job(self, job: Job) -> None:
        """Show one saved job: update its row, or add it at the top (no
        reload of the whole list - it can hold thousands of jobs)."""
        job = self.store.get(job.refnr) or job       # as saved (merged)
        first_seen = self.store.first_seen(job.refnr) or datetime.now().isoformat(timespec="seconds")
        item = self._rows.get(job.refnr)
        if item is not None and self.tree.exists(item):
            values, tags = self._row(job, first_seen, new=True)
            self.tree.item(item, values=values, tags=tags)
            self._items[item] = job
            if self.tree.selection() == (item,):
                self._show_details()
        else:
            self._insert(job, first_seen, new=True, index=0)
            self._update_count()

    def selected_job(self) -> Job | None:
        selection = self.tree.selection()
        return self._items.get(selection[0]) if selection else None

    def _show_details(self) -> None:
        job = self.selected_job()
        text = ""
        if job:
            text = job_summary(job)
        self.details.configure(state="normal")
        self.details.delete("1.0", "end")
        self.details.insert("1.0", text)
        self.details.configure(state="disabled")

    def open_selected(self) -> None:
        job = self.selected_job()
        if job:
            webbrowser.open(job.url)

    def copy_email(self) -> None:
        job = self.selected_job()
        if job and job.emails:
            self.clipboard_clear()
            self.clipboard_append(job.emails[0])
            self._set_status(f"E-Mail kopiert: {job.emails[0]}")
        else:
            self._set_status("Für diese Stelle ist keine E-Mail-Adresse bekannt.")

    def import_files(self) -> None:
        """Fill the list from files saved earlier (CSV / Excel / JSON)."""
        if self.worker and self.worker.is_alive():
            messagebox.showinfo(APP_NAME, "Bitte zuerst die Suche stoppen.", parent=self)
            return
        patterns = " ".join(f"*{suffix}" for suffix in FILE_TYPES)
        names = filedialog.askopenfilenames(
            parent=self, title="Gespeicherte Stellenlisten importieren",
            filetypes=[("Gespeicherte Listen (CSV, Excel, JSON)", patterns), ("Alle Dateien", "*.*")])
        if not names:
            return
        self.configure(cursor="watch")
        self.update_idletasks()
        try:
            result = read_files([Path(n) for n in names])
            counts = self.store.import_jobs(list(result.jobs.values())) if result.jobs else \
                {"new": 0, "updated": 0, "unchanged": 0}
        except Exception as exc:
            log.exception("Import failed")
            messagebox.showerror(APP_NAME, f"Import fehlgeschlagen: {exc}", parent=self)
            return
        finally:
            self.configure(cursor="")
        self.reload_results()
        self._set_status(f"Import: {counts['new']} neue Stellen, {counts['updated']} ergänzt.")
        messagebox.showinfo(APP_NAME, import_report(result, counts), parent=self)

    def export(self) -> None:
        name = f"{self._profile_key()}_{datetime.now():%Y-%m-%d}.csv"
        target = filedialog.asksaveasfilename(
            parent=self, defaultextension=".csv", initialfile=name,
            filetypes=[("CSV für Excel", "*.csv"), ("JSON (alle Daten, z. B. für Claude)", "*.json")])
        if target:
            path = Path(target)
            count = self.store.export_json(path) if path.suffix.lower() == ".json" else self.store.export_csv(path)
            self._set_status(f"{count} Stellen gespeichert in {target}")

    def clear(self) -> None:
        if self.worker and self.worker.is_alive():
            return
        if messagebox.askyesno(APP_NAME, "Alle gespeicherten Stellen löschen?", parent=self):
            self.store.delete_all()
            self.reload_results()

    # -- running a search ---------------------------------------------------
    def current_settings(self) -> RunSettings:
        radius = self.radius_var.get()
        umkreis = None if radius.startswith("ganz") else int(radius.split()[0])
        searches, jobs, _errors = parse_links(self.links_text.get("1.0", "end"))
        return RunSettings(
            wo=self.wo_var.get().strip(), umkreis=umkreis if self.wo_var.get().strip() else None,
            specialties={name for name, var in self.spec_vars.items() if var.get()},
            max_jobs=self._max_jobs(), want_contact=bool(self.contact_var.get()),
            skip_known=bool(self.skip_var.get()), search_urls=searches, job_refs=jobs,
            filter_elektroniker=bool(self.filter_var.get()), profile=self._profile_key(),
            start_pages=dict(self.settings.get("resume_pages") or {}))

    def _max_jobs(self) -> int:
        try:
            value = int(self.max_var.get() or 30)
        except (tk.TclError, ValueError):
            value = 30
        return max(1, min(MAX_JOBS_LIMIT, value))

    def _save_settings(self, settings: RunSettings) -> None:
        self.settings.update({
            "wo": settings.wo, "umkreis": self.radius_var.get(), "max_jobs": settings.max_jobs,
            "want_contact": settings.want_contact, "skip_known": settings.skip_known,
            "specialties": sorted(settings.specialties), "links": self.links_text.get("1.0", "end").strip(),
            "filter_elektroniker": settings.filter_elektroniker, "profile": settings.profile})
        self._write_settings()

    def _write_settings(self) -> None:
        try:
            self.settings_path.write_text(json.dumps(self.settings, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass

    def start(self) -> None:
        if self.worker and self.worker.is_alive():
            return
        _searches, _jobs, errors = parse_links(self.links_text.get("1.0", "end"))
        if errors:
            messagebox.showwarning(APP_NAME, "Diese Zeilen sind keine Links der Jobsuche und werden "
                                   "nicht verwendet:\n\n" + "\n".join(errors[:8]), parent=self)
            if not (_searches or _jobs) and self.links_text.get("1.0", "end").strip():
                return
        settings = self.current_settings()
        if settings.filter_elektroniker and profile(settings.profile)[4] and not settings.specialties:
            messagebox.showinfo(APP_NAME, "Bitte mindestens eine Fachrichtung auswählen.", parent=self)
            return
        self._save_settings(settings)
        self.stop_event.clear()
        self.skip_event.clear()
        self.new_refs: set[str] = set()
        self.start_button.state(["disabled"])
        self.stop_button.state(["!disabled"])
        self._set_status("Browser wird gestartet...")
        self.worker = threading.Thread(target=self._work, args=(settings,), daemon=True, name="jobfinder")
        self.worker.start()

    def stop(self) -> None:
        self.stop_event.set()
        self.skip_event.set()
        self._set_status("Wird angehalten...")

    def skip_captcha(self) -> None:
        self.skip_event.set()
        self._close_captcha()

    def _post(self, kind: str, *payload: Any) -> None:
        self.events.put((kind, payload))

    def _work(self, settings: RunSettings) -> None:
        """Background thread: the whole browser session."""
        session = BrowserSession(self.home / "browser-profile", stop_event=self.stop_event,
                                 skip_event=self.skip_event, **self.browser_options)
        events = RunEvents(
            status=lambda text: self._post("status", text),
            job=lambda job: self._post("job", job),
            specialties=lambda counts: self._post("specialties", counts),
            captcha=lambda job: self._post("captcha", job),
            captcha_done=lambda job, solved: self._post("captcha_done", job, solved),
            position=lambda url, page: self._post("position", url, page),
        )
        try:
            session.start()
            self._post("status", f"Browser gestartet ({session.browser_name}).")
            summary = run(session, settings, known=self.store.is_complete, save=self.store.save, events=events)
            self._post("done", summary)
        except StopRequested:
            self._post("done", {"stopped": True})
        except BrowserNotAvailable as exc:
            self._post("error", str(exc))
        except SearchPageError as exc:
            log.warning("Search stopped: %s", exc)
            self._post("error", "Die Jobsuche hat eine Ergebnisseite auch nach mehreren Versuchen nicht "
                       f"geliefert:\n{exc}\n\nAlles bis hierhin ist gespeichert. Beim nächsten Start geht "
                       "es auf dieser Seite weiter.")
        except Exception as exc:
            log.exception("Search failed")
            self._post("error", f"{type(exc).__name__}: {exc}")
        finally:
            session.close()

    def _poll(self) -> None:
        try:
            while True:
                kind, payload = self.events.get_nowait()
                getattr(self, f"_on_{kind}")(*payload)
        except queue.Empty:
            pass
        finally:
            self.after(self.POLL_MS, self._poll)

    def _on_status(self, text: str) -> None:
        self._set_status(text)

    def _on_job(self, job: Job) -> None:
        self.new_refs.add(job.refnr)
        self._show_job(job)

    def _on_position(self, url: str, page: int) -> None:
        """Remember where the search is, so the next run continues there."""
        resume = dict(self.settings.get("resume_pages") or {})
        if page > 0:
            resume[url] = page
        else:
            resume.pop(url, None)
        self.settings["resume_pages"] = dict(list(resume.items())[-30:])
        self._write_settings()

    def _on_specialties(self, counts: dict) -> None:
        for name, check in self.spec_checks.items():
            base = "Andere / ohne Fachrichtung" if name == OTHER_SPECIALTY else name
            check.configure(text=f"{base} ({counts[name]})" if counts.get(name) else base)

    def _on_captcha(self, job: Job) -> None:
        self._set_status(f"Sicherheitsabfrage ({job.company}): bitte im Browser lösen.", warn=True)
        self._close_captcha()
        self.captcha_window = CaptchaAlert(self, job)
        self._remind()
        self._flash_taskbar()

    def _remind(self) -> None:
        """Sound now and every 30 s while the Sicherheitsabfrage is open."""
        self.alert_sound(self.bell)
        self._captcha_repeat = self.after(30000, self._remind)

    def _on_captcha_done(self, job: Job, solved: bool) -> None:
        self._close_captcha()
        self._set_status("Sicherheitsabfrage gelöst – weiter geht's." if solved
                         else f"Kontaktdaten von {job.company} übersprungen.")

    def _close_captcha(self) -> None:
        if self._captcha_repeat:
            self.after_cancel(self._captcha_repeat)
            self._captcha_repeat = None
        if self.captcha_window is not None:
            try:
                self.captcha_window.destroy()
            except tk.TclError:
                pass
            self.captcha_window = None

    def _flash_taskbar(self) -> None:
        if sys.platform != "win32":
            return
        try:
            import ctypes
            hwnd = int(self.wm_frame(), 16)
            ctypes.windll.user32.FlashWindow(hwnd, True)
        except Exception:
            pass

    def _finish(self) -> None:
        self._close_captcha()
        self.start_button.state(["!disabled"])
        self.stop_button.state(["disabled"])

    def _on_done(self, summary: dict) -> None:
        self._finish()
        self.last_summary = summary
        if summary.get("stopped"):
            self._set_status("Angehalten.")
            return
        with_email = sum(1 for job in self._items.values() if job.refnr in self.new_refs and job.emails)
        if summary.get("limit_reached"):
            reason = (f" Grenze von {summary['opened']} Stellen pro Suchlauf erreicht – "
                      "„Suche starten“ macht dort weiter.")
        elif summary.get("complete"):
            reason = f" Alle Ergebnisseiten gelesen ({summary.get('pages', 0)} Seiten)."
        else:
            reason = ""
        self._set_status(f"Fertig: {summary['opened']} Stellen geöffnet ({with_email} mit E-Mail), "
                         f"{summary['found']} passende gefunden, {summary['skipped']} bereits bekannt "
                         f"übersprungen.{reason}")
        self.done_sound(None)

    def _on_error(self, message: str) -> None:
        self._finish()
        self._set_status("Fehler – siehe Meldung.", warn=True)
        messagebox.showerror(APP_NAME, message, parent=self)

    def on_close(self) -> None:
        self.stop()
        if self.worker and self.worker.is_alive():
            self.worker.join(timeout=5)
        self.destroy()
