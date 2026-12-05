"""
bulk_runner.py - Bulk mode: a folder with thousands of application PDFs and
many drafts, handled one by one.

The window calls the steps (on its worker thread):

1. ``scan(folder)``      every PDF of the folder not sent yet (oldest first);
2. ``load_drafts()``     all drafts of the mailbox (cached by message id) and
                         a word index over them, so finding the drafts of one
                         company does not compare it with every draft;
3. ``step(dry_run)``     ONE PDF: find its draft (exactly one clear match -
                         subject, recipient or "bei <Firma> bewerben"), check
                         it is ready, attach the PDF and send (or send as it
                         is when it already contains this PDF).  Anything that
                         does not fit is skipped with the reason - it never
                         stops the run.

``pause_needed()`` tells the window when to wait: the pause between two
e-mails (with some random variation), Gmail's daily sending limit (counted
over the last 24 hours, the run continues by itself when there is room
again), and pauses after network problems or Gmail's rate limit (growing
waits; the same PDF is tried again).  A send whose outcome is unknown pauses
the run until you continue - it is never retried.
"""

from __future__ import annotations

import logging
import os
import random
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from attachment_manager import (SEND_UNKNOWN, AttachError, AttachmentManager, DraftChangedError,
                                DuplicateAttachmentError)
from auto_sender import file_time
from database import STATUS_ALREADY_ATTACHED, STATUS_DRY_RUN, STATUS_FAILED, STATUS_SUCCESS, Database
from file_scanner import FileScanner, PdfFile, sha256_of_file
from filename_parser import FilenameParser
from gmail_client import (DraftInfo, DraftNotFoundError, GmailApiError, GmailAuthError, GmailClient,
                          GmailError, GmailNetworkError)
from matching_engine import STRONG, MatchingEngine, fold_variants, significant_tokens, tokenize

log = logging.getLogger(__name__)

# Item states
PENDING, SENT, DRY, NO_DRAFT, AMBIGUOUS, NOT_READY, NO_COMPANY, PROBLEM = (
    "pending", "sent", "dry_run", "no_draft", "ambiguous", "not_ready", "no_company", "problem")
STATE_TEXT = {
    PENDING: "wartet", SENT: "gesendet", DRY: "Probelauf", NO_DRAFT: "kein Entwurf",
    AMBIGUOUS: "mehrere Entwürfe", NOT_READY: "Entwurf unfertig", NO_COMPANY: "Firma nicht lesbar",
    PROBLEM: "Problem",
}
SKIPPED = (NO_DRAFT, AMBIGUOUS, NOT_READY, NO_COMPANY, PROBLEM)


@dataclass
class BulkItem:
    path: Path
    company: str = ""
    state: str = PENDING
    detail: str = ""
    draft_subject: str = ""
    recipient: str = ""
    finished_at: str = ""


@dataclass
class StepResult:
    item: BulkItem | None
    retry_same: bool = False          # network / rate limit: same PDF again after a pause
    pause_seconds: float = 0.0
    stop_reason: str = ""             # pause until the user continues
    auth_problem: bool = False


@dataclass
class BulkRunner:
    gmail: GmailClient
    db: Database
    settings: dict[str, Any]
    clock: Callable[[], float] = time.time
    items: list[BulkItem] = field(default_factory=list)
    position: int = 0
    drafts: dict[str, DraftInfo] = field(default_factory=dict)
    _index: dict[str, set[str]] = field(default_factory=dict)
    _errors_in_row: int = 0

    def __post_init__(self) -> None:
        self.parser = FilenameParser(self.settings["filename_parser"])
        self.engine = MatchingEngine(self.settings["matching"].get("generic_email_domains", []))
        self.manager = AttachmentManager(self.gmail, self.db)
        scanner_settings = dict(self.settings["scanner"])
        self.scanner = FileScanner(self.db, scanner_settings)

    # -- settings -------------------------------------------------------------
    @property
    def delay_seconds(self) -> float:
        return max(0.0, float(self.settings.get("bulk_delay_seconds", 20)))

    @property
    def daily_limit(self) -> int:
        return max(1, int(self.settings.get("bulk_daily_limit", 400)))

    # -- 1. the PDFs ----------------------------------------------------------
    def scan(self, folder: Path) -> int:
        """Every PDF of the folder that was not sent yet, oldest first."""
        found = []
        with os.scandir(folder) as entries:
            for entry in entries:
                if not entry.is_file() or not entry.name.lower().endswith(".pdf"):
                    continue
                try:
                    st = entry.stat()
                except OSError:
                    continue
                if self.scanner._temp_reason(entry.name, st):
                    continue
                found.append((file_time(st), entry.name, Path(entry.path)))
        found.sort()
        self.items = []
        for _t, _name, path in found:
            record = self.db.find_blocking_record(sha256_of_file(path))
            if record is None or (record.status == STATUS_ALREADY_ATTACHED and not record.send_status):
                self.items.append(BulkItem(path))
        self.position = 0
        return len(self.items)

    # -- 2. the drafts --------------------------------------------------------
    def load_drafts(self, progress: Callable[[int, int], None] | None = None) -> int:
        infos, _truncated = self.gmail.fetch_all_drafts(max_drafts=20000, progress=progress)
        self.drafts = {d.draft_id: d for d in infos}
        self._index = {}
        for draft in infos:
            self._add_to_index(draft)
        return len(self.drafts)

    @staticmethod
    def _words(draft: DraftInfo) -> set[str]:
        parts = [draft.subject, draft.body_text]
        for _kind, name, address in draft.recipients:
            parts += [name, address.replace("@", " ").replace(".", " ").replace("-", " "),
                      address.split("@")[-1].split(".")[0]]
        words: set[str] = set()
        for text in parts:
            for folded in fold_variants(text or ""):
                words.update(tokenize(folded))
        return words

    def _add_to_index(self, draft: DraftInfo) -> None:
        for word in self._words(draft):
            self._index.setdefault(word, set()).add(draft.draft_id)

    def _forget(self, draft_id: str) -> None:
        draft = self.drafts.pop(draft_id, None)
        if draft is not None:
            for word in self._words(draft):
                self._index.get(word, set()).discard(draft_id)

    def candidates(self, company: str) -> list[DraftInfo]:
        """Drafts that contain the company's words (or its compact form)."""
        ids: set[str] = set()
        for folded in fold_variants(company):
            core = significant_tokens(tokenize(folded))
            if not core:
                continue
            common = set.intersection(*(self._index.get(t, set()) for t in core))
            ids |= common | self._index.get("".join(core), set())
        return [self.drafts[i] for i in ids if i in self.drafts]

    def choose(self, company: str) -> tuple[DraftInfo | None, str, str]:
        """(draft, state, detail) - exactly one clear match, or why not."""
        candidates = self.candidates(company)
        strong = [m for m in self.engine.match(company, candidates).all_matches if m.strength == STRONG]
        if len(strong) == 1:
            return strong[0].draft, PENDING, strong[0].evidence_summary()
        if len(strong) > 1:
            return None, AMBIGUOUS, f"{len(strong)} Entwürfe passen klar zu '{company}' - einen löschen"
        if candidates:
            return None, NO_DRAFT, f"'{company}' steht nur irgendwo im Text eines Entwurfs (nicht eindeutig)"
        return None, NO_DRAFT, f"kein Entwurf für '{company}'"

    # -- 3. one PDF -----------------------------------------------------------
    @property
    def done(self) -> bool:
        return self.position >= len(self.items)

    def counts(self) -> dict[str, int]:
        result = {state: 0 for state in STATE_TEXT}
        for item in self.items:
            result[item.state] += 1
        return result

    def retry_skipped(self) -> int:
        """Put skipped PDFs back in the queue (e.g. after writing drafts)."""
        again = [i for i in self.items if i.state in SKIPPED]
        for item in again:
            item.state, item.detail = PENDING, ""
        self.items = [i for i in self.items if i.state != PENDING] + again
        self.position = len(self.items) - len(again)
        return len(again)

    def step(self, dry_run: bool) -> StepResult:
        if self.done:
            return StepResult(None)
        item = self.items[self.position]
        result = self._handle(item, dry_run)
        if not result.retry_same:
            self.position += 1
            item.finished_at = datetime.now().strftime("%H:%M:%S")
        return result

    def _skip(self, item: BulkItem, state: str, detail: str) -> StepResult:
        item.state, item.detail = state, detail
        return StepResult(item)

    def _handle(self, item: BulkItem, dry_run: bool) -> StepResult:
        parsed = self.parser.parse(item.path.name)
        if not parsed.ok:
            return self._skip(item, NO_COMPANY, parsed.error or "")
        item.company = parsed.company
        try:
            st = item.path.stat()
            pdf = PdfFile(path=item.path, size=st.st_size, mtime=st.st_mtime, sha256=sha256_of_file(item.path))
        except OSError as exc:
            return self._skip(item, PROBLEM, f"Datei nicht lesbar: {exc}")
        if self.db.was_sent(pdf.sha256):
            return self._skip(item, PROBLEM, "dieses PDF wurde schon gesendet")
        draft, state, detail = self.choose(item.company)
        if draft is None:
            return self._skip(item, state, detail)
        item.draft_subject, item.recipient = draft.subject, draft.primary_recipient
        if not draft.to or not draft.subject.strip() or len(" ".join(draft.body_text.split())) < 20:
            return self._skip(item, NOT_READY, "Entwurf ohne Empfänger, Betreff oder Text")
        try:
            try:
                plan = self.manager.prepare(pdf, item.company, draft)
            except DraftChangedError:
                fresh = self.gmail.get_draft_info(draft.draft_id)     # edited since loading
                self._forget(draft.draft_id)
                self.drafts[fresh.draft_id] = fresh
                self._add_to_index(fresh)
                draft = fresh
                plan = self.manager.prepare(pdf, item.company, draft)
            outcome = self.manager.execute(plan, dry_run=dry_run, send=True)
        except DuplicateAttachmentError as exc:
            if not exc.exact_duplicate:
                return self._skip(item, PROBLEM, str(exc))
            outcome = self.manager.send_already_attached(pdf, item.company, draft, dry_run=dry_run)
        except DraftNotFoundError:
            self._forget(draft.draft_id)
            return self._skip(item, NO_DRAFT, "Entwurf existiert nicht mehr (gesendet oder gelöscht)")
        except GmailAuthError as exc:
            return StepResult(item, retry_same=True, stop_reason=f"Gmail-Anmeldung: {exc}", auth_problem=True)
        except GmailApiError as exc:
            if exc.status == 429 or "rate" in (exc.reason or "").lower():
                return self._error_pause(item, f"Gmail-Limit erreicht ({exc})", base=60)
            return self._skip(item, PROBLEM, str(exc))
        except GmailNetworkError as exc:
            return self._error_pause(item, f"Verbindungsproblem ({exc})", base=20)
        except (AttachError, GmailError) as exc:
            return self._skip(item, PROBLEM, str(exc))
        self._errors_in_row = 0
        if outcome.status == STATUS_DRY_RUN:
            item.state, item.detail = DRY, outcome.message
            return StepResult(item)
        if outcome.status == STATUS_SUCCESS and outcome.sent:
            self._forget(draft.draft_id)
            item.state, item.detail = SENT, outcome.message
            return StepResult(item)
        if outcome.status == STATUS_FAILED:
            # Nothing was changed in Gmail (connection, rate limit ...): the
            # same PDF is tried again after a pause.
            rate = "rate limit" in outcome.message.lower()
            return self._error_pause(item, f"nicht angehängt: {outcome.message}", base=60 if rate else 20)
        item.state, item.detail = PROBLEM, outcome.message
        if outcome.send_status == SEND_UNKNOWN:
            return StepResult(item, stop_reason="Senden mit unklarem Ergebnis - bitte im Gmail-Ordner "
                                                "'Gesendet' prüfen, dann 'Weiter'.")
        return StepResult(item)

    def _error_pause(self, item: BulkItem, reason: str, base: float) -> StepResult:
        self._errors_in_row += 1
        if self._errors_in_row > 6:
            self._errors_in_row = 0
            return StepResult(item, retry_same=True, stop_reason=f"{reason} - mehrmals hintereinander. "
                                                                 "Pausiert, 'Weiter' versucht es erneut.")
        wait = min(base * 2 ** (self._errors_in_row - 1), 900)
        item.detail = f"{reason} - neuer Versuch in {int(wait)} s"
        return StepResult(item, retry_same=True, pause_seconds=wait)

    # -- pacing ----------------------------------------------------------------
    def next_delay(self) -> float:
        """Pause before the next e-mail (with a little random variation)."""
        base = self.delay_seconds
        return base + random.uniform(0, base * 0.3) if base else 0.0

    def limit_wait(self) -> float:
        """Seconds to wait because of the daily limit (0 = room left)."""
        now = datetime.fromtimestamp(self.clock(), tz=timezone.utc)
        sent = self.db.sent_times_since((now - timedelta(hours=24)).isoformat(timespec="seconds"))
        if len(sent) < self.daily_limit:
            return 0.0
        oldest = datetime.fromisoformat(sent[len(sent) - self.daily_limit])
        return max(60.0, (oldest + timedelta(hours=24) - now).total_seconds() + 60)

    def sent_last_24h(self) -> int:
        now = datetime.fromtimestamp(self.clock(), tz=timezone.utc)
        return len(self.db.sent_times_since((now - timedelta(hours=24)).isoformat(timespec="seconds")))
