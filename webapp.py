"""Web window for Bewerbung Attach Assistant.

The interface is one HTML page (web/index.html) served from 127.0.0.1 with a
random token, shown in the app's own window (pywebview = WebView2 on
Windows; if that is missing: Edge/Chrome in app mode without extensions,
otherwise the default browser).  Everything it does goes through the same
code as the classic window: company choice and letters (pflege_csv,
bereiche), Gmail (gmail_client, attachment_manager) and the history database.

Safety is unchanged: nothing is sent in test mode, every e-mail goes through
CsvRunner (draft -> attach -> verify -> send) and the daily limit / pause
between e-mails apply.  File dialogs belong to the app window (or a hidden Tk root).
"""
from __future__ import annotations

import json
import re
import logging
import os
import queue
import secrets
import subprocess
import sys
import threading
import time
from concurrent.futures import Future
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from attachment_manager import AttachmentManager
from bereiche import (ELEKTRO_FACH, LetterTooLong, BereichStore, build_application, curated_paths, guess_bereich,
                      is_missing, short_cv_note)
from bulk_runner import STATE_TEXT
from config import APP_NAME, APP_VERSION, Config
from gmail_client import (CredentialsFileError, GmailAuthError, GmailClient, install_client_secret_file,
                          revoke_token)
from pflege_csv import (FINDER_D, ONLINE, POST, STATUS_ELSEWHERE, post_letters, aspekt_note, satz_review, PRIORITIES, Company, CsvRunner, bereich_rules, contact_warnings, curate, read_csv,
                        select_companies, write_curated_csv, write_workbook)
from secure_storage import TokenStore

log = logging.getLogger("webapp")

WEB_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).parent)) / "web"
RESULTS_KEPT = 1000
STATUS_NAMES = {"basis": "base PDF", "unterschrift": "signature", "text": "letter text",
                "update": "Elektroniker update"}
PRIORITY_TEXT = {"A": "job ad", "B": "trains (proven)", "C": "fitting company", "D": "other"}


class UserError(Exception):
    """Shown to the user as it is."""


# --------------------------------------------------------------------------
# Run of a company list (same rules as the classic window's Bulk tab)
# --------------------------------------------------------------------------

class Run:
    """Drives a CsvRunner in its own thread: start, pause, stop, pause
    between e-mails, daily limit, error pauses, results."""

    def __init__(self, runner: CsvRunner, folder: Path, dry_run: Callable[[], bool],
                 on_sent: Callable[[], None] = lambda: None, on_auth_problem: Callable[[], None] = lambda: None):
        self.runner, self.folder, self.dry_run = runner, folder, dry_run
        self.on_sent, self.on_auth_problem = on_sent, on_auth_problem
        self.state = "loading"          # loading / running / paused / stopped / finished
        self.reason = "Reading the list ..."
        self.next_at = 0.0
        self.in_flight = False
        self.started = 0.0
        self.step_times: list[float] = []
        self.results: list[dict[str, str]] = []      # newest first
        self.current = ""
        self.lock = threading.Lock()
        self.thread = threading.Thread(target=self._loop, daemon=True, name="run")

    def start(self) -> None:
        self.thread.start()

    # -- controls ------------------------------------------------------------
    def pause(self) -> None:
        if self.state == "running":
            self.state, self.reason = "paused", "Paused by you."

    def resume(self) -> None:
        if self.state == "paused":
            self.state, self.reason, self.next_at = "running", "", 0.0

    def stop(self) -> None:
        if self.state in ("loading", "running", "paused"):
            self.state = "stopped"
            self.reason = "Stopped." + (" (after the current e-mail)" if self.in_flight else "")

    @property
    def active(self) -> bool:
        return self.state in ("loading", "running", "paused") or self.in_flight

    def _schedule(self, delay: float, reason: str) -> None:
        self.next_at, self.reason = time.monotonic() + delay, reason

    # -- the loop ------------------------------------------------------------
    def _loop(self) -> None:
        runner = self.runner
        try:
            todo = runner.scan(self.folder)
            skipped = runner.skipped_at_start
            note = ("; left out: " + ", ".join(f"{k} {len(v)}" for k, v in skipped.items())) if skipped else ""
            self.reason = f"{todo} to do{note} - loading your drafts ..."
            runner.load_drafts(progress=lambda i, total: setattr(self, "reason", f"Loading drafts {i} / {total} ..."))
        except Exception as exc:                       # noqa: BLE001 - shown to the user
            log.exception("Run could not start")
            self.state, self.reason = "stopped", f"Could not start: {exc}"
            return
        if self.state == "stopped":
            return
        self.started, self.state, self.reason = time.monotonic(), "running", ""
        while True:
            if self.state == "stopped":
                return
            if self.state == "paused" or time.monotonic() < self.next_at:
                time.sleep(0.2)
                continue
            if runner.done:
                self.state, self.reason = "finished", "every company of this run is done."
                return
            wait = runner.limit_wait()
            if wait > 0:
                when = (datetime.now() + timedelta(seconds=wait)).strftime("%a %H:%M")
                self._schedule(wait, f"Daily limit of {runner.daily_limit} e-mails reached - "
                                     f"continues by itself at {when}.")
                continue
            self.in_flight, began = True, time.monotonic()
            self.current = runner.items[runner.position].company
            try:
                result = runner.step(self.dry_run())
            except Exception as exc:                   # noqa: BLE001 - skip this company, keep going
                log.exception("Step failed")
                runner.position += 1
                self._schedule(1, f"Unexpected error, company skipped: {exc}")
                continue
            finally:
                self.in_flight, self.current = False, ""
                self.step_times = (self.step_times + [time.monotonic() - began])[-30:]
            self._after_step(result)

    def _after_step(self, result) -> None:
        item = result.item
        if item is not None and not result.retry_same:
            entry = {"time": item.finished_at, "company": item.company, "email": item.recipient,
                     "state": item.state, "text": STATE_TEXT.get(item.state, item.state), "detail": item.detail}
            with self.lock:
                self.results.insert(0, entry)
                del self.results[RESULTS_KEPT:]
            if item.state == "sent":
                self.on_sent()
        if self.state != "running":
            return
        if result.stop_reason:
            self.state, self.reason = "paused", f"Paused: {result.stop_reason}"
            if result.auth_problem:
                self.on_auth_problem()
            return
        if result.pause_seconds:
            self._schedule(result.pause_seconds, f"Waiting: {item.detail}")
            return
        sent = item is not None and item.state in ("sent", "dry_run")
        self._schedule(self.runner.next_delay() if sent else 0.2, "")

    # -- for the page --------------------------------------------------------
    def snapshot(self) -> dict[str, Any]:
        runner = self.runner
        counts = runner.counts() if runner.items else {}
        total = len(runner.items)
        pending = counts.get("pending", 0)
        handled = total - pending
        reason = self.reason
        if self.state == "running" and not self.in_flight:
            left = self.next_at - time.monotonic()
            if left > 0.5:
                reason = (reason + " - " if reason else "") + f"next e-mail in {int(left + 0.5)} s"
        if self.in_flight:
            reason = f"Working on {self.current} ..."
        sent = counts.get("sent", 0) + counts.get("dry_run", 0)
        skipped = {STATE_TEXT.get(k, k): v for k, v in counts.items()
                   if v and k not in ("sent", "dry_run", "pending")}
        with self.lock:
            results = list(self.results[:300])
        return {"state": self.state, "reason": reason, "total": total, "handled": handled, "sent": sent,
                "skipped": skipped, "skipped_total": sum(skipped.values()), "pending": pending,
                "eta": self._eta(counts) if total and self.started else "",
                "sent_24h": runner.sent_last_24h(), "daily_limit": runner.daily_limit, "results": results}

    def _eta(self, counts: dict[str, int]) -> str:
        runner = self.runner
        remaining = counts.get("pending", 0)
        handled = len(runner.items) - remaining
        step = sum(self.step_times) / len(self.step_times) if self.step_times else 2.0
        sent_share = (counts.get("sent", 0) + counts.get("dry_run", 0)) / handled if handled else 1.0
        per_item = step + runner.delay_seconds * 1.15 * sent_share
        if not remaining:
            return ""
        to_send = remaining * sent_share
        room = max(0, runner.daily_limit - runner.sent_last_24h())
        if to_send > room:
            days = 1 + int((to_send - room) // runner.daily_limit)
            return f"about {int(to_send)} more e-mails - needs {days} more day(s) because of the daily limit"
        end = datetime.now() + timedelta(seconds=remaining * per_item)
        return f"about {60 / max(per_item, 0.1):.1f} per minute - finished around {end:%a %H:%M}"


# --------------------------------------------------------------------------
# Everything the page can ask for
# --------------------------------------------------------------------------

class Controller:
    def __init__(self, config: Config, db, *, token_store: TokenStore | None = None,
                 gmail_factory: Callable[..., GmailClient] | None = None, force_dry_run: bool = False,
                 dialogs: "Dialogs | None" = None, open_path: Callable[[Path], None] | None = None,
                 sound: Callable[[], None] | None = None):
        self.config, self.db, self.paths = config, db, config.paths
        self.token_store = token_store or TokenStore(config.paths.token_file)
        self.gmail_factory = gmail_factory or GmailClient.connect
        self.force_dry_run = force_dry_run
        self.dialogs = dialogs or Dialogs()
        self.open_path = open_path or open_in_system
        self.sound = sound or _default_sound
        self.bereiche = BereichStore(self.paths.root)
        self.gmail: GmailClient | None = None
        self.gmail_state = "disconnected"          # disconnected / connecting / connected / expired
        self.gmail_note = ""
        self.run: Run | None = None
        import updater
        self.updater = updater
        self._update_info: dict[str, Any] | None = None
        self._update_lock = threading.Lock()
        self._update_checked = 0.0
        self.analysis: dict[str, Any] = {}
        self._analysis_id = 0
        self.notices: list[dict[str, Any]] = []
        self._notice_id = 0
        self.busy = ""                             # background job shown on the page (curation, ...)
        self._curation_stop = {"flag": False}

    # -- small helpers -------------------------------------------------------
    @property
    def data(self) -> dict[str, Any]:
        return self.config.data

    def save_config(self) -> None:
        try:
            self.config.save()
        except OSError as exc:
            log.warning("Could not save settings: %s", exc)

    @property
    def dry_run(self) -> bool:
        return self.force_dry_run or bool(self.config.dry_run)

    def notify(self, text: str, kind: str = "info") -> None:
        self._notice_id += 1
        self.notices = (self.notices + [{"id": self._notice_id, "text": text, "kind": kind}])[-20:]

    def bereich(self):
        key = self.data.get("web_bereich") or ""
        items = self.bereiche.all()
        found = next((b for b in items if b.key == key), None)
        if found is None:                       # name chosen in the classic window
            found = next((b for b in items if b.name == self.data.get("bulk_bereich")), None)
        return found

    def list_path(self) -> Path | None:
        b = self.bereich()
        saved = self.data.get("bereich_lists", {}).get(b.key, "") if b else ""
        if not saved and b is not None and b.name == self.data.get("bulk_bereich"):
            saved = self.data.get("pflege_csv", "")
        self._remember_list_folders()
        return Path(saved) if saved and Path(saved).is_file() else None

    def _remember_list_folders(self) -> None:
        """A status set in any of the user's lists blocks the company (pflege_csv.LIST_FOLDERS)."""
        import pflege_csv
        for value in list(self.data.get("bereich_lists", {}).values()) + [self.data.get("pflege_csv", "")]:
            if value and Path(value).parent.is_dir():
                pflege_csv.LIST_FOLDERS.add(Path(value).parent)

    def priorities(self) -> list[str]:
        chosen = self.data.get("web_priorities")
        return [p for p in PRIORITIES if p in chosen] if isinstance(chosen, list) else list(PRIORITIES)

    @property
    def one_per_org(self) -> bool:
        return True                     # always one application per organisation (domain and name)

    # -- state for the page ----------------------------------------------------
    def state(self) -> dict[str, Any]:
        b = self.bereich()
        path = self.list_path()
        run = self.run.snapshot() if self.run is not None else None
        problems = self.problems()
        running = self.run is not None and self.run.active
        if running:
            next_text = "Running. You can pause or stop at any time."
        elif problems:
            next_text = problems[0]
        else:
            next_text = "Ready. Press the start button."
        return {
            "app": APP_NAME, "version": APP_VERSION,
            "gmail": {"state": self.gmail_state, "email": self.gmail.account_email if self.gmail else "",
                      "note": self.gmail_note},
            "dry_run": self.dry_run, "dry_run_locked": self.force_dry_run,
            "bereiche": [self._bereich_summary(x) for x in self.bereiche.all()],
            "bereich": b.key if b else "",
            "list": {"path": str(path) if path else "", "name": path.name if path else ""},
            "analysis": self.analysis,
            "options": {"priorities": self.priorities(), "delay": int(self.data.get("bulk_delay_seconds", 20)),
                        "limit": int(self.data.get("bulk_daily_limit", 400)), "one_per_org": self.one_per_org},
            "problems": problems, "next": next_text, "running": running,
            "run": run, "busy": self.busy, "notices": self.notices,
        }

    def _bereich_summary(self, b) -> dict[str, Any]:
        status = b.status()
        missing = [STATUS_NAMES.get(k, k) for k, v in status.items() if is_missing(v)]
        note = status.get("lebenslauf", "")
        short = short_cv_note(note)
        return {"key": b.key, "name": b.name, "ready": not missing, "missing": missing,
                "note": short, "note_full": note,
                "list": Path(self.data.get("bereich_lists", {}).get(b.key, "")).name}

    def problems(self) -> list[str]:
        result = []
        if self.gmail is None:
            result.append("Connect Gmail.")
        if self.list_path() is None:
            result.append("Choose the company list.")
        b = self.bereich()
        if b is None:
            result.append("Choose what you apply as.")
        elif not b.ready:
            result.append(f"Set up '{b.name}' in Bereiche (missing: "
                          + ", ".join(STATUS_NAMES.get(k, k) for k, v in b.status().items() if is_missing(v)) + ").")
        if not self.priorities():
            result.append("Tick at least one of A-D.")
        return result

    # -- Gmail -----------------------------------------------------------------
    def connect_gmail(self, interactive: bool = True) -> dict[str, Any]:
        if self.gmail_state == "connecting":
            return {"ok": True}
        if interactive and not self.paths.client_secret_file.exists():
            return {"need_credentials": True}
        self.gmail_state, self.gmail_note = "connecting", ("Complete the sign-in in your browser ..."
                                                           if interactive else "")

        def task() -> None:
            try:
                client = self.gmail_factory(self.paths, self.token_store, interactive=interactive,
                                            timeout_seconds=self.config.oauth_timeout_seconds,
                                            url_callback=lambda url: log.info("Sign-in link: %s", url))
            except Exception as exc:                  # noqa: BLE001 - shown on the page
                self.gmail = None
                self.gmail_state = "expired" if isinstance(exc, GmailAuthError) else "disconnected"
                self.gmail_note = "" if not interactive else str(exc)
                if interactive:
                    self.notify(f"Gmail not connected: {exc}", "error")
                return
            self.gmail, self.gmail_state, self.gmail_note = client, "connected", ""
            try:
                messages = AttachmentManager(client, self.db).recover_interrupted() if self.db.list_incomplete() \
                    else []
                for message in messages:
                    log.info("Recovery: %s", message)
            except Exception as exc:                  # noqa: BLE001
                log.warning("Recovery check failed: %s", exc)

        threading.Thread(target=task, daemon=True, name="gmail-connect").start()
        return {"ok": True}

    def choose_credentials(self) -> dict[str, Any]:
        chosen = self.dialogs.open_file("Choose the OAuth client file (JSON)", [("JSON", "*.json")])
        if not chosen:
            return {"ok": False}
        try:
            install_client_secret_file(Path(chosen), self.paths)
        except (CredentialsFileError, OSError) as exc:
            raise UserError(f"This file cannot be used: {exc}") from exc
        return self.connect_gmail(True)

    def disconnect_gmail(self) -> dict[str, Any]:
        if self.run is not None and self.run.active:
            raise UserError("Stop the run first.")
        revoke_token(self.token_store)
        self.gmail, self.gmail_state = None, "disconnected"
        return {"ok": True}

    # -- list, Bereich, options --------------------------------------------------
    def choose_list(self) -> dict[str, Any]:
        current = self.list_path()
        name = self.dialogs.open_file("Choose the company list", [("CSV", "*.csv"), ("All files", "*.*")],
                                      initial=str(current.parent) if current else None)
        if not name:
            return {"ok": False}
        return self.set_list(name)

    def set_list(self, name: str) -> dict[str, Any]:
        path = Path(name)
        if not path.is_file():
            raise UserError(f"File not found: {path}")
        guess = guess_bereich(self.bereiche.all(), path.name)
        if guess is not None:
            self.data["web_bereich"] = guess.key
            self.data["bulk_bereich"] = guess.name
        b = self.bereich()
        lists = dict(self.data.get("bereich_lists", {}))
        if b is not None:
            lists[b.key] = str(path)
        self.data["bereich_lists"] = lists
        self.data["pflege_csv"] = str(path)
        self.save_config()
        self.analyse()
        return {"ok": True}

    def set_bereich(self, key: str) -> dict[str, Any]:
        b = next((x for x in self.bereiche.all() if x.key == key), None)
        if b is None:
            raise UserError("Unknown Bereich.")
        self.data["web_bereich"], self.data["bulk_bereich"] = b.key, b.name
        self.save_config()
        self.analyse()
        return {"ok": True}

    def set_options(self, body: dict[str, Any]) -> dict[str, Any]:
        if "priorities" in body:
            self.data["web_priorities"] = [p for p in PRIORITIES if p in body["priorities"]]
        if "delay" in body:
            self.data["bulk_delay_seconds"] = max(0, min(3600, int(body["delay"])))
        if "limit" in body:
            self.data["bulk_daily_limit"] = max(1, min(5000, int(body["limit"])))
        self.save_config()
        if "priorities" in body:
            self.analyse()
        return {"ok": True}

    def set_really(self, on: bool) -> dict[str, Any]:
        if self.force_dry_run and on:
            raise UserError("The app was started in locked test mode (--dry-run).")
        self.config.dry_run = not on
        self.save_config()
        log.info("Test mode %s", "off - e-mails are sent" if on else "on")
        return {"ok": True}

    def analyse(self) -> None:
        """Count at once what the list gives (no Gmail)."""
        path, b = self.list_path(), self.bereich()
        self._analysis_id += 1
        ident = self._analysis_id
        if path is None or b is None:
            self.analysis = {}
            return
        sent, priorities, one_per_org = self.bereiche.sent_list(), set(self.priorities()), self.one_per_org
        self.analysis = {"loading": True, "file": path.name}

        def task() -> None:
            try:
                rows = read_csv(path)
                cur = curate(rows, sent, bereich=b, one_per_org=one_per_org)
            except Exception as exc:                  # noqa: BLE001 - shown on the page
                result = {"error": f"Could not read the list: {exc}", "file": path.name}
            else:
                chosen = [c for c in cur.companies if c.priority in priorities]
                reasons: dict[str, int] = {}
                for reason in cur.row_reasons.values():
                    key = reason.split(" (")[0]
                    reasons[key] = reasons.get(key, 0) + 1
                guess = guess_bereich(self.bereiche.all(), path.name)
                result = {
                    "file": path.name, "rows": len(rows), "with_mail": len(rows) - reasons.get("ohne E-Mail", 0),
                    "applications": len(chosen),
                    "counts": {p: sum(1 for c in cur.companies if c.priority == p) for p in PRIORITIES},
                    "left_out": {k: n for k, n in reasons.items() if k != "ohne E-Mail"},
                    "mismatch": guess.name if guess is not None and guess.key != b.key else "",
                    "warnings": contact_warnings(chosen),
                    "unclear_names": sum(1 for c in chosen if c.unclear),
                }
                if b.specialty_mode == "elektro":
                    known = sum(1 for c in chosen if c.fach)
                    result["fach"] = {"known": known, "neutral": len(chosen) - known}
            if ident == self._analysis_id:
                self.analysis = result

        threading.Thread(target=task, daemon=True, name="analyse").start()

    # -- curation (Excel overview) ---------------------------------------------
    def curate_list(self) -> dict[str, Any]:
        path, b = self.list_path(), self.bereich()
        if path is None or b is None:
            raise UserError("Choose the list and what you apply as first.")
        if self.busy:
            raise UserError("Please wait - " + self.busy)
        xlsx, out_csv = curated_paths(path, b, self.bereiche.all())
        gmail, sent, one_per_org = self.gmail, self.bereiche.sent_list(), self.one_per_org
        self._curation_stop = stop = {"flag": False}
        self.busy = "making the Excel overview ..."

        def progress(n: int, total: int) -> None:
            self.busy = f"checking Gmail 'Sent' {n} / {total} ..."

        def task() -> None:
            try:
                rows = read_csv(path)
                curation = curate(rows, sent, gmail.sent_to if gmail is not None else None, bereich=b,
                                  one_per_org=one_per_org, stop=lambda: stop["flag"], progress=progress)
                write_workbook(curation, xlsx)
                write_curated_csv(curation, out_csv)
            except Exception as exc:                  # noqa: BLE001
                log.exception("Curation failed")
                self.notify(f"Excel overview failed: {exc}", "error")
            else:
                checked = "Gmail 'Sent' checked" if curation.gmail_checked else "Gmail not checked (not connected)"
                self.notify(f"{xlsx.name} saved: {len(curation.companies)} applications; {checked}. "
                            "The curated list is now selected.", "ok")
                self.set_list(str(out_csv))
                self.open_path(xlsx)
            finally:
                self.busy = ""

        threading.Thread(target=task, daemon=True, name="curate").start()
        return {"ok": True}

    # -- specialties (Elektroniker) ----------------------------------------------
    def review(self) -> dict[str, Any]:
        path, b = self.list_path(), self.bereich()
        if path is None or b is None:
            raise UserError("Choose the list and what you apply as first.")
        saved = self._saved_specialties(b)
        rows_in, reasons = read_csv(path), {}
        companies, _ = select_companies(rows_in, self.bereiche.sent_list(), reasons, **bereich_rules(b),
                                        one_per_org=self.one_per_org, allow_d=self._approved_d(b))
        prios = set(self.priorities())
        finder = any(c.finder_list for c in companies)
        rows = [{"email": c.email, "name": c.name, "ort": c.ort or c.city, "detected": c.fach,
                 "fach": saved.get(c.email, c.fach), "ad": c.reason, "satz": self._satz(c, b.job_mode),
                 "check": self._check(b, c) if finder or b.job_mode else None}
                for c in companies if c.priority in prios]
        found = (lambda c: c.konkreter_aspekt) if b.job_mode else (lambda c: c.satz_status or c.firmensatz)

        def left_out(prefix: str) -> list[dict[str, str]]:
            return [{"name": rows_in[i].get("name", "?"), "why": why[len(prefix):].strip(" :;")}
                    for i, why in sorted(reasons.items()) if why.startswith(prefix)]
        finder = finder or any(why.startswith((FINDER_D, POST, ONLINE)) for why in reasons.values())
        return {"needed": b.specialty_mode == "elektro", "companies": rows, "choices": [""] + list(ELEKTRO_FACH),
                "sentences": any(found(c) for c in companies if c.priority in prios) or finder,
                "check": finder or b.job_mode,
                "d_list": left_out(FINDER_D) + [{"name": c.raw_name or c.name, "why": c.spricht_dagegen,
                                                 "approved": True} for c in companies if "freigegeben" in c.reason],
                "online": left_out(ONLINE), "post": left_out(POST),
                "status_elsewhere": left_out(STATUS_ELSEWHERE)}

    # D rows the user approved (JobFinder lists), per Bereich
    def _approved_d(self, b) -> list[str]:
        try:
            return list(json.loads((b.path / "d_freigabe.json").read_text(encoding="utf-8")))
        except (OSError, ValueError, TypeError):
            return []

    def _save_approved_d(self, b, names: list[str]) -> None:
        try:
            (b.path / "d_freigabe.json").write_text(json.dumps(sorted({str(n) for n in names if n}),
                                                               ensure_ascii=False, indent=1), encoding="utf-8")
        except OSError:
            pass

    def make_post_letters(self) -> dict[str, Any]:
        """PDFs for the companies without e-mail (by post) - nothing is e-mailed."""
        path, b = self.list_path(), self.bereich()
        if path is None or b is None:
            raise UserError("Choose the list and what you apply as first.")
        if not b.ready:
            raise UserError(f"Bereich '{b.name}' is not set up yet (tab Bereiche).")
        out = Path(self.config.watch_folder) / "post_letters" / b.file_word
        made = post_letters(path, b, out)
        if made:
            self.open_path(out)
        return {"ok": True, "count": len(made), "folder": str(out)}

    @staticmethod
    def _check(b, c) -> dict[str, Any]:
        """What the user checks before each send (JobFinder lists)."""
        from bereiche import aspekt_sentence, fill, letter_values
        from firmensatz import pruefen_hits
        values = letter_values(b, c)
        return {"prio": c.priority, "passung": c.passung, "stelle": values.get("stelle", ""),
                "anrede": c.anrede, "satz": aspekt_sentence(b, c) if b.job_mode else "",
                "aspekt_used": bool(values.get("konkreter_aspekt")) if b.job_mode else False,
                "fakt": c.aspekt_fakt, "auto": c.aspekt_auto and bool(values.get("konkreter_aspekt")), "quelle": c.aspekt_quelle or c.aspekt_quelle_url,
                "betreff": fill(b.mail_subject, values).strip() + values.get("betreff_zusatz", ""),
                "email": c.email, "pruefen": c.pruefen, "pruefen_hits": pruefen_hits(c.pruefen),
                "hinweis": c.notes if re.search(r"arbeitsagentur|zav|different e-mail", c.notes or "", re.I) else ""}

    @staticmethod
    def _satz(c, job: bool = False) -> dict[str, str]:
        """The finder's company sentence of one company, for checking it against its source
        (jobs: the konkreter_aspekt of "..., sondern auch ___.")."""
        if job:
            why = aspekt_note(c)
            return {"used": "nein" if why else "ja", "text": c.konkreter_aspekt, "kurz": "",
                    "quelle": c.aspekt_quelle_url, "sicherheit": c.aspekt_sicherheit, "fakt": "", "why": why,
                    "im_satz": ""}
        used, satz, kurz, quelle, sicherheit, fakt, why = satz_review(c)
        return {"used": used, "text": satz, "kurz": kurz, "quelle": quelle, "sicherheit": sicherheit,
                "fakt": fakt, "why": why, "im_satz": c.firma_im_satz}

    def _saved_specialties(self, b) -> dict[str, str]:
        try:
            return json.loads((b.path / "fachrichtungen.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _save_specialties(self, b, companies: list[dict[str, str]], chosen: dict[str, str]) -> dict[str, str]:
        saved = self._saved_specialties(b)
        for c in companies:
            value = chosen.get(c["email"], c["fach"])
            if value != c["detected"]:
                saved[c["email"]] = value
            else:
                saved.pop(c["email"], None)
        try:
            (b.path / "fachrichtungen.json").write_text(json.dumps(saved, ensure_ascii=False, indent=1),
                                                        encoding="utf-8")
        except OSError:
            pass
        return {c["email"]: chosen.get(c["email"], c["fach"]) for c in companies}

    # -- the run -----------------------------------------------------------------
    def start(self, body: dict[str, Any]) -> dict[str, Any]:
        if self.run is not None and self.run.active:
            raise UserError("A run is already going.")
        problems = self.problems()
        if problems:
            raise UserError(problems[0])
        path, b = self.list_path(), self.bereich()
        overrides = None
        if b.specialty_mode == "elektro":
            if not isinstance(body.get("specialties"), dict):
                raise UserError("Check the specialties first.")
            overrides = self._save_specialties(b, self.review()["companies"], body["specialties"])
        if isinstance(body.get("send_d"), list):
            self._save_approved_d(b, body["send_d"])
        folder = Path(self.config.watch_folder)
        folder.mkdir(parents=True, exist_ok=True)
        runner = CsvRunner(self.gmail, self.db, self.data, path, b, self.priorities(),
                           sent=self.bereiche.sent_list(), fach_overrides=overrides, one_per_org=self.one_per_org,
                           allow_d=self._approved_d(b))

        def auth_problem() -> None:
            self.gmail, self.gmail_state = None, "expired"

        self.run = Run(runner, folder, lambda: self.dry_run, on_sent=self.sound, on_auth_problem=auth_problem)
        self.run.start()
        log.info("Run started: %s as %s (%s)", path.name, b.name, "test run" if self.dry_run else "SENDING")
        return {"ok": True}

    def pause(self) -> dict[str, Any]:
        if self.run is not None:
            self.run.pause() if self.run.state == "running" else self.run.resume()
        return {"ok": True}

    def stop(self) -> dict[str, Any]:
        self._curation_stop["flag"] = True
        if self.run is not None:
            self.run.stop()
        return {"ok": True}

    def save_report(self) -> dict[str, Any]:
        if self.run is None or not self.run.runner.items:
            raise UserError("No run yet.")
        target = self.dialogs.save_file("Save report", f"report_{datetime.now():%Y-%m-%d_%H%M}.csv",
                                        [("CSV", "*.csv")])
        if not target:
            return {"ok": False}
        import csv
        with open(target, "w", newline="", encoding="utf-8-sig") as fh:
            writer = csv.writer(fh, delimiter=";")
            writer.writerow(["Firma", "E-Mail", "Ergebnis", "Zeit", "Details"])
            for item in self.run.runner.items:
                writer.writerow([item.company, item.recipient, STATE_TEXT.get(item.state, item.state),
                                 item.finished_at, item.detail])
        return {"ok": True, "message": f"Report saved: {Path(target).name}"}

    # -- Bereiche page -------------------------------------------------------------
    def bereich_detail(self, key: str) -> dict[str, Any]:
        b = self._get_bereich(key)
        status = b.status()
        return {**self._bereich_summary(b),
                "status": [{"name": STATUS_NAMES.get(k, k), "value": v, "ok": not is_missing(v)}
                           for k, v in status.items() if k != "lebenslauf"],
                "fields": {"name": b.name, "titel": b.titel, "subject": b.subject, "mail_subject": b.mail_subject,
                           "file_word": b.file_word},
                "job": bool(b.job_mode),
                "letter": "\n\n".join(b.paragraphs), "anlagen": "\n".join(b.anlagen),
                "letter_position": b.letter_position, "folder": str(b.path),
                "elektro": b.specialty_mode == "elektro"}

    def _get_bereich(self, key: str):
        b = self.bereiche.get(key)
        if b is None:
            raise UserError("Unknown Bereich.")
        return b

    def bereich_save(self, body: dict[str, Any]) -> dict[str, Any]:
        import re
        b = self._get_bereich(body.get("key", ""))
        for key in ("name", "titel", "subject", "mail_subject", "file_word"):
            value = str(body.get("fields", {}).get(key, "")).strip()
            if value:
                setattr(b, key, value)
        if "letter" in body:
            b.paragraphs = [" ".join(p.split()) for p in re.split(r"\n\s*\n", body["letter"]) if p.strip()]
        if "anlagen" in body:
            b.anlagen = [a.strip().lstrip("-–").strip() for a in body["anlagen"].splitlines() if a.strip()]
        if "letter_position" in body:
            b.letter_position = max(1, int(body["letter_position"] or 1))
        b.save()
        return {"ok": True, "message": f"'{b.name}' saved."}

    def bereich_file(self, key: str, kind: str) -> dict[str, Any]:
        b = self._get_bereich(key)
        types = [("PDF", "*.pdf")] if kind == "basis" else [("Image", "*.png *.jpg *.jpeg")]
        title = "Choose the base PDF (whole application WITHOUT Anschreiben)" if kind == "basis" \
            else "Choose your signature (PNG/JPG)"
        name = self.dialogs.open_file(title, types + [("All files", "*.*")])
        if not name:
            return {"ok": False}
        try:
            b.set_file(kind, Path(name))
        except Exception as exc:                      # noqa: BLE001
            raise UserError(f"Could not use this file: {exc}") from exc
        return {"ok": True}

    def bereich_add_pages(self, key: str) -> dict[str, Any]:
        """Append a PDF (e.g. the anabin printout) to the end of the base PDF."""
        b = self._get_bereich(key)
        if not b.file("basis").exists():
            raise UserError("Choose the base PDF first.")
        name = self.dialogs.open_file("Choose the PDF to add at the end (e.g. the anabin printout)",
                                      [("PDF", "*.pdf"), ("All files", "*.*")])
        if not name:
            return {"ok": False}
        try:
            count = b.add_pages(Path(name))
        except Exception as exc:                      # noqa: BLE001
            raise UserError(f"Could not add this file: {exc}") from exc
        return {"ok": True, "message": f"{count} page(s) added to the end of the base PDF. "
                                       "Check the Anlagen list matches."}

    def bereich_new(self, name: str) -> dict[str, Any]:
        if not name.strip():
            raise UserError("Give the new Bereich a name.")
        b = self.bereiche.create(name.strip())
        return {"ok": True, "key": b.key}

    def bereich_preview(self, key: str) -> dict[str, Any]:
        b = self._get_bereich(key)
        if not b.ready:
            raise UserError("Not ready yet: add the base PDF, the signature and the letter text.")
        sample = Company(name="Musterfirma GmbH", email="bewerbung@musterfirma.de", priority="A",
                         street="Musterstraße 1", city="70173 Stuttgart", ort="Stuttgart",
                         fach="Energie- und Gebäudetechnik")
        try:
            data = build_application(b, sample)
        except LetterTooLong as exc:
            raise UserError(f"The Anschreiben does not fit on one page ({exc}). Shorten the text a little.") from exc
        target = b.path / "Vorschau.pdf"
        target.write_bytes(data)
        self.open_path(target)
        return {"ok": True}

    def bereich_open(self, key: str) -> dict[str, Any]:
        self.open_path(self._get_bereich(key).path)
        return {"ok": True}

    def auto_import(self) -> dict[str, Any]:
        done = self.bereiche.auto_import()
        return {"ok": True, "message": (f"Imported: {', '.join(done)}" if done else "Nothing new found.")}

    # -- history -------------------------------------------------------------------
    # -- update ---------------------------------------------------------------

    def update_check(self, force: bool = False) -> dict[str, Any]:
        """Asks GitHub at most every 10 minutes (the page asks after loading and
        then every 15 minutes); force=True ("Check again") asks now."""
        with self._update_lock:
            if force or self._update_info is None or self._update_info.get("offline") or \
                    time.time() - self._update_checked > 600:
                self._update_info = self.updater.check()
                self._update_checked = time.time()
            return self._update_info

    def start_update(self) -> None:
        try:
            self.updater.start_update()
        except RuntimeError as exc:
            raise UserError(str(exc)) from None

    # -- bounces ---------------------------------------------------------------
    def bounces(self) -> dict[str, Any]:
        return {"rows": self.db.bounces(), "busy": self.busy.startswith("checking Gmail for bounces")}

    def scan_bounces(self) -> dict[str, Any]:
        """Searches Gmail for e-mails that came back (read only).  Their
        addresses never get an application again; a company is then written
        to at its next own address."""
        if self.gmail is None:
            raise UserError("Connect Gmail first.")
        if self.busy:
            raise UserError("Please wait - " + self.busy)
        self.busy = "checking Gmail for bounces ..."
        gmail = self.gmail

        def task() -> None:
            try:
                found = gmail.find_bounces()
                new = [b["address"] for b in found if self.db.add_bounce(b["address"], b["reason"], b["message_id"])]
            except Exception as exc:                  # noqa: BLE001
                log.exception("Bounce check failed")
                self.notify(f"Bounce check failed: {exc}", "error")
            else:
                self.notify(f"{len(found)} undeliverable addresses in Gmail, {len(new)} new: "
                            + (", ".join(new[:6]) + (" ..." if len(new) > 6 else "") if new else "nothing new")
                            + ". They will not get an application again.", "ok")
            finally:
                self.busy = ""

        threading.Thread(target=task, daemon=True, name="bounces").start()
        return {"ok": True}

    def history(self) -> dict[str, Any]:
        rows = []
        for r in self.db.list_history(limit=500):
            rows.append({"time": r.local_time(fmt="%Y-%m-%d %H:%M"), "status": r.status,
                         "label": r.status_label, "company": r.company_name or "", "pdf": r.pdf_filename,
                         "subject": r.draft_subject or "", "to": r.draft_recipients or "",
                         "sent": bool(r.sent_at)})
        return {"rows": rows}


def _default_sound() -> None:
    try:
        from sound import play_success_sound
        play_success_sound()
    except Exception:                                   # noqa: BLE001 - a sound is not important
        pass


def open_in_system(path: Path) -> None:
    try:
        if sys.platform == "win32":
            os.startfile(str(path))                     # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(path)])
        else:
            subprocess.Popen(["xdg-open", str(path)])
    except OSError as exc:
        log.warning("Could not open %s: %s", path, exc)


# --------------------------------------------------------------------------
# File dialogs (main thread, hidden Tk window)
# --------------------------------------------------------------------------

class Dialogs:
    """Runs file dialogs on the main thread; other threads wait for the answer."""

    def __init__(self) -> None:
        self.calls: "queue.Queue[tuple[Callable, tuple, Future]]" = queue.Queue()
        self._root = None

    def _call(self, fn, *args):
        if threading.current_thread() is threading.main_thread():
            return fn(*args)
        future: Future = Future()
        self.calls.put((fn, args, future))
        return future.result()

    def process(self, timeout: float = 0.3) -> None:
        try:
            fn, args, future = self.calls.get(timeout=timeout)
        except queue.Empty:
            return
        try:
            future.set_result(fn(*args))
        except Exception as exc:                        # noqa: BLE001
            future.set_exception(exc)

    def _tk(self):
        import tkinter as tk
        if self._root is None:
            self._root = tk.Tk()
            self._root.withdraw()
        self._root.attributes("-topmost", True)
        self._root.update()
        return self._root

    def open_file(self, title: str, types, initial: str | None = None) -> str:
        def ask():
            from tkinter import filedialog
            return filedialog.askopenfilename(parent=self._tk(), title=title, filetypes=types,
                                              initialdir=initial) or ""
        return self._call(ask)

    def save_file(self, title: str, initial_name: str, types) -> str:
        def ask():
            from tkinter import filedialog
            return filedialog.asksaveasfilename(parent=self._tk(), title=title, initialfile=initial_name,
                                                filetypes=types, defaultextension=types[0][1][1:]) or ""
        return self._call(ask)

    def close(self) -> None:
        if self._root is not None:
            try:
                self._root.destroy()
            except Exception:                           # noqa: BLE001
                pass
            self._root = None


# --------------------------------------------------------------------------
# HTTP server
# --------------------------------------------------------------------------

def make_server(controller: Controller, port: int = 0) -> tuple[ThreadingHTTPServer, str, str]:
    token = secrets.token_urlsafe(24)
    state = {"last_ping": time.time(), "classic": False, "quit": False}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args) -> None:           # quiet
            pass

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, data: Any, code: int = 200) -> None:
            self._send(code, json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

        def _local(self) -> bool:
            return (self.headers.get("Host") or "").split(":")[0] in ("127.0.0.1", "localhost")

        def _authorized(self) -> bool:
            return self._local() and secrets.compare_digest(self.headers.get("X-Token", ""), token)

        def do_GET(self) -> None:                       # noqa: N802
            url = urlparse(self.path)
            if url.path.startswith("/fonts/") and self._local():
                f = WEB_DIR / "fonts" / Path(url.path).name
                if f.is_file() and f.suffix == ".woff2":
                    return self._send(200, f.read_bytes(), "font/woff2")
                return self._send(404, b"", "text/plain")
            if url.path == "/":
                if not self._local() or parse_qs(url.query).get("t", [""])[0] != token:
                    return self._send(403, b"Forbidden", "text/plain")
                html = (WEB_DIR / "index.html").read_text(encoding="utf-8").replace("__TOKEN__", token)
                return self._send(200, html.encode("utf-8"), "text/html; charset=utf-8")
            if not self._authorized():
                return self._json({"error": "forbidden"}, 403)
            state["last_ping"] = time.time()
            query = {k: v[0] for k, v in parse_qs(url.query).items()}
            routes: dict[str, Callable[[], Any]] = {
                "/api/state": controller.state,
                "/api/review": controller.review,
                "/api/history": controller.history,
                "/api/bounces": controller.bounces,
                "/api/update": lambda: controller.update_check(query.get("force") == "1"),
                "/api/bereich": lambda: controller.bereich_detail(query.get("key", "")),
            }
            self._dispatch(routes.get(url.path))

        def do_POST(self) -> None:                      # noqa: N802
            if not self._authorized():
                return self._json({"error": "forbidden"}, 403)
            state["last_ping"] = time.time()
            length = min(int(self.headers.get("Content-Length") or 0), 2_000_000)
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except ValueError:
                return self._json({"error": "bad request"}, 400)
            c = controller

            def classic() -> dict[str, Any]:
                if c.run is not None and c.run.active:
                    raise UserError("Stop the run first.")
                state["classic"] = True
                return {"ok": True}

            def update() -> dict[str, Any]:
                if c.run is not None and c.run.active:
                    raise UserError("Stop the run first.")
                c.start_update()
                state["quit"] = True
                return {"ok": True}

            routes: dict[str, Callable[[], Any]] = {
                "/api/ping": lambda: {"ok": True},
                "/api/update": update,
                "/api/gmail/connect": lambda: c.connect_gmail(True),
                "/api/gmail/credentials": c.choose_credentials,
                "/api/gmail/disconnect": c.disconnect_gmail,
                "/api/list/choose": c.choose_list,
                "/api/bereich/select": lambda: c.set_bereich(body.get("key", "")),
                "/api/options": lambda: c.set_options(body),
                "/api/really": lambda: c.set_really(bool(body.get("on"))),
                "/api/curate": c.curate_list,
                "/api/start": lambda: c.start(body),
                "/api/post_letters": c.make_post_letters,
                "/api/pause": c.pause,
                "/api/stop": c.stop,
                "/api/report": c.save_report,
                "/api/bereich/save": lambda: c.bereich_save(body),
                "/api/bereich/file": lambda: c.bereich_file(body.get("key", ""), body.get("kind", "")),
                "/api/bereich/addpages": lambda: c.bereich_add_pages(body.get("key", "")),
                "/api/bereich/new": lambda: c.bereich_new(body.get("name", "")),
                "/api/bereich/preview": lambda: c.bereich_preview(body.get("key", "")),
                "/api/bereich/open": lambda: c.bereich_open(body.get("key", "")),
                "/api/bereich/import": c.auto_import,
                "/api/bounces/scan": c.scan_bounces,
                "/api/classic": classic,
            }
            self._dispatch(routes.get(urlparse(self.path).path))

        def _dispatch(self, fn: Callable[[], Any] | None) -> None:
            if fn is None:
                return self._json({"error": "not found"}, 404)
            try:
                return self._json(fn())
            except UserError as exc:
                return self._json({"error": str(exc)}, 400)
            except Exception as exc:                    # noqa: BLE001
                log.exception("Request failed")
                return self._json({"error": f"Something went wrong: {exc}"}, 500)

    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    httpd.daemon_threads = True
    httpd.app_state = state                             # type: ignore[attr-defined]
    threading.Thread(target=httpd.serve_forever, daemon=True, name="http").start()
    return httpd, f"http://127.0.0.1:{httpd.server_address[1]}/?t={token}", token


# --------------------------------------------------------------------------
# Window
# --------------------------------------------------------------------------

def find_browser() -> str | None:
    """Edge (on every Windows 10/11 PC) or Chrome, for a window without
    tabs and address bar."""
    candidates = []
    if sys.platform == "win32":
        for base in (os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles"),
                     os.environ.get("LOCALAPPDATA")):
            if base:
                candidates += [Path(base) / "Microsoft/Edge/Application/msedge.exe",
                               Path(base) / "Google/Chrome/Application/chrome.exe"]
    else:
        import shutil
        for name in ("microsoft-edge", "google-chrome", "chromium", "chromium-browser"):
            found = shutil.which(name)
            if found:
                candidates.append(Path(found))
    return next((str(p) for p in candidates if p.is_file()), None)


QUIET_BROWSER_FLAGS = [
    # Fallback window only (no pywebview): no first-run pages, extensions,
    # sync, component downloads or background traffic.
    "--no-first-run", "--no-default-browser-check", "--disable-extensions", "--disable-component-extensions-with-background-pages",
    "--disable-sync", "--disable-background-networking", "--disable-component-update", "--disable-default-apps",
    "--disable-breakpad", "--no-pings", "--disable-domain-reliability", "--metrics-recording-only",
    "--disable-features=Translate,msEdgeShopping,msEdgeCollections,EdgeCollections,msUndersideButton,"
    "msImplicitSignin,msEdgeSidebarV2,msEdgeWelcomePage",
]


def open_window(url: str, profile_dir: Path) -> subprocess.Popen | None:
    browser = find_browser()
    if browser is None:
        import webbrowser
        webbrowser.open(url)
        return None
    profile_dir.mkdir(parents=True, exist_ok=True)
    # Own profile folder: a separate browser process that lives exactly as
    # long as the window (so closing the window ends the app).
    return subprocess.Popen([browser, f"--app={url}", f"--user-data-dir={profile_dir}", "--window-size=1440,920",
                             *QUIET_BROWSER_FLAGS])


def _webview_types(types) -> tuple[str, ...]:
    """Tk file types [("CSV", "*.csv")] -> pywebview ("CSV (*.csv)",)."""
    import re
    return tuple(f"{re.sub(r'[^\w ]', ' ', label).strip() or 'Files'} ({';'.join(pattern.split())})"
                 for label, pattern in types)


class WebviewDialogs:
    """File dialogs of the app window itself (pywebview); any thread may ask."""

    def __init__(self, window) -> None:
        self.window = window

    @staticmethod
    def _first(result) -> str:
        if not result:
            return ""
        return str(result if isinstance(result, str) else result[0])

    def _kind(self, name: str):
        import webview
        dialog = getattr(webview, "FileDialog", None)
        return getattr(dialog, name) if dialog is not None else getattr(webview, f"{name}_DIALOG")

    def open_file(self, title: str, types, initial: str | None = None) -> str:
        return self._first(self.window.create_file_dialog(self._kind("OPEN"), directory=initial or "",
                                                          file_types=_webview_types(types)))

    def save_file(self, title: str, initial_name: str, types) -> str:
        return self._first(self.window.create_file_dialog(self._kind("SAVE"), save_filename=initial_name,
                                                          file_types=_webview_types(types)))

    def process(self, timeout: float = 0.3) -> None:
        time.sleep(timeout)

    def close(self) -> None:
        pass


def load_webview():
    """pywebview if it is installed and not switched off (None otherwise)."""
    if os.environ.get("BEWERBUNG_BROWSER_WINDOW") == "1":
        return None
    try:
        import webview
    except Exception:                                   # noqa: BLE001 - not installed / no GUI backend
        return None
    return webview


def _native_window(webview, url: str, controller: Controller, state: dict, storage: Path) -> None:
    """The app's own window (WebView2 on Windows): no browser, no profile,
    no extensions.  Blocks the main thread until the window is closed."""
    window = webview.create_window(f"{APP_NAME} {APP_VERSION}", url, width=1440, height=920,
                                   min_size=(980, 640), background_color="#f5f1e8", text_select=True)
    closed = threading.Event()
    window.events.closed += lambda *_: closed.set()
    browser_dialogs, controller.dialogs = controller.dialogs, WebviewDialogs(window)

    def watch() -> None:                                # runs in a pywebview thread
        while not closed.wait(0.3):
            if state["classic"] or state["quit"]:
                time.sleep(0.4)                         # let the page show its last message
                window.destroy()
                return

    storage.mkdir(parents=True, exist_ok=True)
    kwargs: dict[str, Any] = {"private_mode": False, "storage_path": str(storage)}
    if sys.platform == "win32":
        kwargs["gui"] = "edgechromium"
    try:
        webview.start(watch, **kwargs)
    finally:
        browser_dialogs.close()


def _browser_window(url: str, controller: Controller, state: dict, profile: Path) -> None:
    window = open_window(url, profile)
    started = time.time()
    try:
        while not (state["classic"] or state["quit"]):
            controller.dialogs.process(0.3)
            if window is not None and window.poll() is not None:
                if time.time() - started < 10:
                    window = None                       # handed over to a running browser: use pings
                else:
                    break                               # window closed
            if window is None and time.time() - state["last_ping"] > 120:
                break                                   # browser tab closed
    finally:
        if window is not None and window.poll() is None:
            window.terminate()


def run_web(config: Config, db, *, force_dry_run: bool = False) -> str:
    """Serve the page and show it in the app's own window until it is closed.
    Returns "classic" when the user asked for the classic window."""
    controller = Controller(config, db, force_dry_run=force_dry_run)
    if controller.token_store.exists():
        controller.connect_gmail(interactive=False)
    controller.analyse()
    threading.Thread(target=lambda: controller.bereiche.auto_import(), daemon=True, name="import").start()
    httpd, url, _token = make_server(controller, int(os.environ.get("BEWERBUNG_WEB_PORT", "0")))
    state = httpd.app_state                             # type: ignore[attr-defined]
    log.info("Web window at %s", url.split("?")[0])
    webview = load_webview()
    try:
        shown = False
        if webview is not None:
            try:
                _native_window(webview, url, controller, state, config.paths.root / "window_storage")
                shown = True
            except Exception:                           # noqa: BLE001 - e.g. WebView2 runtime missing
                log.exception("App window failed - using the browser window instead")
                controller.dialogs = Dialogs()
        if not shown:
            _browser_window(url, controller, state, config.paths.root / "window_profile")
    finally:
        if controller.run is not None:
            controller.run.stop()
            deadline = time.time() + 60
            while controller.run.in_flight and time.time() < deadline:   # finish the current e-mail
                time.sleep(0.2)
        httpd.shutdown()
        controller.dialogs.close()
    return "classic" if state["classic"] else "closed"
