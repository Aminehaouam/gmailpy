"""
pflege_csv.py - "Run from CSV": Pflegefachmann applications straight from a
company list.

For each company of the CSV: build the Anschreiben, build the application PDF
(Anschreiben, CV, certificates - 6 pages), create the Gmail draft, attach the
PDF with the existing verified attach code and send it.

* The letter text, page layout, fonts, CV, certificates (base.pdf) and the
  signature are those of Bewerbungs_App.html (Desktop\\bewsystem): the app
  reads the files embedded in that page, nothing is redrawn or invented.
* Company choice is BROAD: every company with a usable e-mail address is
  taken, ordered by priority
      A  job ad for Pflegefachmann
      B  training proven on the website
      C  care facility without proof (nursing home, hospital, clinic,
         ambulatory care, rehab) - they usually train
      D  everything else with an e-mail (assisted living, care flat shares,
         day care, only a secondary address ...)
  Left out are only: no e-mail, obviously no care employer (pharmacy,
  doctor's practice, medical supply store), companies already applied to
  (sent list of the HTML app + this app's history + Gmail "Sent" at send
  time) and duplicates (one application per organisation / e-mail domain,
  the best address of it: bewerbung@, ausbildung@, karriere@, personal@ ...).
* The PDF goes to <Bewerbungen>\\sent_pdfs\\ - a subfolder, so the folder
  watcher never picks it up - and is attached by exactly this path.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import random
import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

log = logging.getLogger(__name__)

JOB_TITLE = "Pflegefachmann"
SUBJECT = f"Bewerbung um einen Ausbildungsplatz zum {JOB_TITLE} (m/w/d)"
SENDER = ["Amine Haouam", "Cité El Zouhour 1", "12017 Tébessa", "Algerien"]
PARAGRAPHS = [
    "mein Name ist Amine Haouam, ich bin 22 Jahre alt und komme aus Algerien. Hiermit bewerbe ich mich um einen "
    "Ausbildungsplatz zum Pflegefachmann in Ihrer Einrichtung. Besonders interessiert mich an der Pflege, dass man "
    "Menschen in unterschiedlichen Lebenssituationen begleitet, sie individuell unterstützt und gemeinsam im Team "
    "für ihr Wohlbefinden sorgt.",
    "Zurzeit engagiere ich mich ehrenamtlich beim Algerischen Roten Halbmond und unterstütze unter anderem "
    "regelmäßig die Betreuung älterer Menschen in einem Altenheim. Dabei habe ich erste Erfahrungen im Umgang mit "
    "älteren Menschen gesammelt und gelernt, wie wichtig Geduld, Aufmerksamkeit und ein respektvoller Umgang sind. "
    "Besonders schätze ich den persönlichen Kontakt und die Möglichkeit, Menschen durch kleine Gesten und "
    "Unterstützung im Alltag eine Hilfe zu sein. Diese Erfahrungen haben meinen Wunsch bestärkt, beruflich in der "
    "Pflege zu arbeiten.",
    "Ich möchte Teil Ihres Pflegeteams werden, meine Kolleginnen und Kollegen im Arbeitsalltag unterstützen und von "
    "ihren Erfahrungen lernen. Dabei ist es mir wichtig, mich zuverlässig einzubringen und den Bewohnerinnen und "
    "Bewohnern beziehungsweise Patientinnen und Patienten mit Respekt, Einfühlungsvermögen und "
    "Verantwortungsbewusstsein zu begegnen.",
    "Um mich im Pflegealltag sicher verständigen zu können, möchte ich in Deutschland einen C1-Deutschkurs an einer "
    "Hochschule besuchen und insbesondere meine medizinischen und pflegerischen Sprachkenntnisse vertiefen. "
    "Außerdem möchte ich mich beruflich weiterentwickeln, an Fortbildungen und Workshops teilnehmen und mich "
    "langfristig auch in Berufsverbänden wie dem Deutschen Berufsverband für Pflegeberufe (DBfK) engagieren.",
    "Mein ÖSD-Zertifikat B2 habe ich bereits bestanden. Um die Einreise und die erforderlichen Unterlagen kümmere "
    "ich mich selbst.",
    "Da ich derzeit noch in Algerien lebe, würde ich mich sehr freuen, wenn wir uns zunächst in einem Videogespräch "
    "kennenlernen könnten.",
]
ANLAGEN = ["Lebenslauf", "ÖSD-Zertifikat B2", "Bachelorzeugnis", "Abiturzeugnis mit Notenübersicht"]
MAX_PDF_BYTES = 20 * 1024 * 1024
PAGES = 6

FREE_MAIL = re.compile(r"^(gmail|googlemail|web|gmx|t-online|yahoo|hotmail|outlook|aol|freenet|arcor|online|"
                       r"icloud|posteo|mail)\.")
EMAIL_RE = re.compile(r"^[^@\s,;]+@[^@\s,;]+\.[a-z]{2,}$")
NOT_CARE = re.compile(r"apotheke|sanitätshaus|sanitaetshaus|arztpraxis|zahnarzt|hausarzt|praxis für|optiker|"
                      r"hörgeräte|physiotherapie", re.I)
CORE_TYPES = re.compile(r"pflegeheim|krankenhaus|klinik|ambulant|pflegedienst|reha|sozialstation|altenheim|"
                        r"seniorenzentrum|stellenanzeige", re.I)
_PREFERRED = ("bewerbung", "ausbildung", "azubi", "karriere", "jobs", "job", "personal", "hr", "recruiting",
              "pflegeschule", "schule")
PRIORITIES = ("A", "B", "C", "D")
PRIORITY_TEXT = {"A": "Stellenanzeige", "B": "bildet aus (belegt)", "C": "Pflegeeinrichtung",
                 "D": "sonstige mit E-Mail"}


def domain_key(email: str) -> str:
    """Organisation key: the domain, or the whole address for free-mail."""
    email = email.lower().strip()
    domain = email.split("@", 1)[-1]
    return email if FREE_MAIL.match(domain) else domain


_WRONG_DEPARTMENT = re.compile(r"rettsan|rettung|notfall|fsj|bfd|freiwillig|ehrenamt|spende|presse|datenschutz|"
                               r"buchhaltung|rechnung|einkauf|technik|kita|schule\.de$|noreply|no-reply", re.I)


def _rank_address(email: str) -> int:
    local = email.split("@", 1)[0].lower()
    if _WRONG_DEPARTMENT.search(local):
        return 100                     # wrong department: only if nothing else exists
    for index, word in enumerate(_PREFERRED):
        if word in local:
            return index
    return len(_PREFERRED) + (1 if local in ("info", "kontakt", "mail", "office", "verwaltung") else 0)


def read_csv(path: Path) -> list[dict[str, str]]:
    raw = Path(path).read_bytes()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1252", errors="replace")
    header = text.split("\n", 1)[0]
    delimiter = max(";,\t", key=header.count)
    rows = csv.DictReader(io.StringIO(text), delimiter=delimiter)
    return [{(k or "").strip().lower(): (v or "").strip() for k, v in row.items()} for row in rows]


# --------------------------------------------------------------------------
# Company choice
# --------------------------------------------------------------------------

@dataclass
class Company:
    name: str
    email: str
    priority: str
    street: str = ""
    city: str = ""
    anrede: str = "Sehr geehrte Damen und Herren,"
    line2: str = "Personalabteilung"
    beginn: str = "2027"
    kind: str = ""
    score: int = 0
    reason: str = ""            # why this priority
    other_emails: list[str] = field(default_factory=list)
    row_index: int = -1         # position in the original list


def _emails_of(row: dict[str, str]) -> list[str]:
    found: list[str] = []
    for value in (row.get("email", ""), row.get("other_emails", ""), row.get("osm_email", "")):
        for part in re.split(r"[\s,;|]+", value):
            part = part.strip().strip(".").lower()
            if part.startswith("mailto:"):
                part = part[7:]
            if EMAIL_RE.match(part) and part not in found:
                found.append(part)
    return found


def _priority(row: dict[str, str], main_email: bool) -> tuple[str, str]:
    if row.get("ad_url") or row.get("ad_title"):
        return "A", "Stellenanzeige: " + (row.get("ad_title") or "")[:80]
    if (row.get("evidence") or "").lower() == "yes":
        return "B", "Ausbildung auf der Website belegt"
    if main_email and CORE_TYPES.search((row.get("type") or "") + " " + (row.get("name") or "")):
        return "C", f"{row.get('type') or 'Pflegeeinrichtung'} (bildet meist aus)"
    return "D", (row.get("type") or "sonstige") + ("" if main_email else ", nur Nebenadresse")


def _salutation(contact: str) -> tuple[str, str]:
    """Like the HTML app: a named Frau/Herr -> personal salutation and
    "z. Hd." line, else Damen und Herren / Personalabteilung."""
    person = re.sub(r"\s*\(.*\)\s*$", "", contact or "")
    role = (re.search(r"\(([^)]+)\)", contact or "") or [None, ""])[1]
    match = re.match(r"^(Frau|Herr)n?\s+(.+)$", person)
    if not match:
        return "Sehr geehrte Damen und Herren,", "Personalabteilung"
    title, name = match.groups()
    anrede = f"Sehr geehrte{'r' if title == 'Herr' else ''} {title} {name.split(' ')[-1]},"
    line2 = f"z. Hd. {'Herrn' if title == 'Herr' else 'Frau'} {name}"
    if role and role != "Ansprechpartner":
        line2 += f" | {role}"
    return anrede, line2


DUPLICATE = "doppelt (gleiche Organisation - eine Bewerbung an die beste Adresse)"


def select_companies(rows: Iterable[dict[str, str]], sent: Iterable[str] = (),
                     row_reasons: dict[int, str] | None = None) -> tuple[list[Company], dict[str, list[str]]]:
    """All companies to write to (priority A-D, best first) and the left-out
    ones by reason (row_reasons: original row position -> reason)."""
    row_reasons = {} if row_reasons is None else row_reasons
    sent_keys = {domain_key(s) for s in sent if s} | {s.lower() for s in sent if s}
    skipped: dict[str, list[str]] = {}
    best: dict[str, Company] = {}

    def skip(reason: str, row: dict[str, str]) -> None:
        skipped.setdefault(reason, []).append(row.get("name", "?"))
        row_reasons[index] = reason

    for index, row in enumerate(rows):
        name = re.sub(r"\s+", " ", row.get("name", "")).strip()
        emails = _emails_of(row)
        if not name or not emails:
            skip("ohne E-Mail", row)
            continue
        if NOT_CARE.search(f"{row.get('type', '')} {name}"):
            skip("kein Pflege-Arbeitgeber", row)
            continue
        main = (row.get("email") or "").lower().strip()
        ranked = sorted(emails, key=_rank_address)
        chosen = main if main in emails and _rank_address(main) < 100 else ranked[0]
        if any(domain_key(e) in sent_keys or e in sent_keys for e in emails):
            skip("schon beworben", row)
            continue
        priority, why = _priority(row, chosen == main)
        address = re.match(r"^(.+?),\s*(\d{5})\s+(.+)$", row.get("address") or "")
        anrede, line2 = _salutation(row.get("contact", ""))
        start_year = (row.get("ad_start") or "")[:4]
        company = Company(
            name=name, email=chosen, priority=priority, reason=why, kind=row.get("type", ""),
            street=address.group(1) if address else "", city=f"{address.group(2)} {address.group(3)}" if address else "",
            anrede=anrede, line2=line2, beginn=start_year if start_year.isdigit() and start_year >= "2027" else "2027",
            score=int(row.get("score") or 0) if (row.get("score") or "").lstrip("-").isdigit() else 0,
            other_emails=[e for e in emails if e != chosen], row_index=index)
        key = domain_key(chosen)
        current = best.get(key)
        if current is None or (company.priority, -company.score, _rank_address(chosen)) < \
                (current.priority, -current.score, _rank_address(current.email)):
            if current is not None:
                skipped.setdefault(DUPLICATE, []).append(current.name)
                row_reasons[current.row_index] = DUPLICATE
            best[key] = company
        else:
            skip(DUPLICATE, row)
    chosen_list = sorted(best.values(), key=lambda c: (c.priority, -c.score, c.name))
    return chosen_list, skipped


@dataclass
class Curation:
    rows: list[dict[str, str]]
    companies: list[Company]
    row_reasons: dict[int, str]
    gmail_checked: bool = False

    def counts(self) -> dict[str, int]:
        result = {f"{p} - {PRIORITY_TEXT[p]}": sum(1 for c in self.companies if c.priority == p) for p in PRIORITIES}
        for reason in self.row_reasons.values():
            result[f"ausgelassen: {reason}"] = result.get(f"ausgelassen: {reason}", 0) + 1
        return result


GMAIL_SENT = "schon beworben (laut Gmail 'Gesendet')"


def curate(rows: list[dict[str, str]], sent: Iterable[str] = (), sent_check: Callable[[str], bool] | None = None,
           progress: Callable[[int, int], None] | None = None, stop: Callable[[], bool] | None = None) -> Curation:
    """Smart curation of a raw company list: the broad choice of
    select_companies, plus (if sent_check is given) a search of Gmail "Sent"
    for every chosen organisation - companies already written to outside the
    app come off the list."""
    row_reasons: dict[int, str] = {}
    companies, _skipped = select_companies(rows, sent, row_reasons)
    checked = False
    if sent_check is not None:
        kept = []
        for n, company in enumerate(companies, 1):
            if stop and stop():
                kept.extend(companies[n - 1:])
                break
            if progress:
                progress(n, len(companies))
            if sent_check(domain_key(company.email)):
                row_reasons[company.row_index] = GMAIL_SENT
            else:
                kept.append(company)
        else:
            checked = True
        companies = kept
    return Curation(rows, companies, row_reasons, checked)


def write_workbook(curation: Curation, target: Path) -> None:
    """Excel file: Auswahl (sorted A-D, chosen address, Anrede ... and all
    original columns), Ausgelassen (every other row with its reason),
    Übersicht."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter
    original = list(curation.rows[0].keys()) if curation.rows else []
    book = Workbook()
    chosen = book.active
    chosen.title = "Auswahl"
    chosen.append(["prioritaet", "prioritaet_text", "grund", "gewaehlte_email", "anrede", "empfaengerzeile",
                   "beginn"] + original)
    fills = {"A": "C6EFCE", "B": "DDEBF7", "C": "FFF2CC", "D": "F2F2F2"}
    for c in curation.companies:
        row = curation.rows[c.row_index] if 0 <= c.row_index < len(curation.rows) else {}
        chosen.append([c.priority, PRIORITY_TEXT[c.priority], c.reason, c.email, c.anrede, c.line2, c.beginn]
                      + [row.get(k, "") for k in original])
        for cell in chosen[chosen.max_row][:7]:
            cell.fill = PatternFill("solid", fgColor=fills[c.priority])
    left_out = book.create_sheet("Ausgelassen")
    left_out.append(["grund"] + original)
    for index in sorted(curation.row_reasons):
        left_out.append([curation.row_reasons[index]] + [curation.rows[index].get(k, "") for k in original])
    overview = book.create_sheet("Übersicht")
    overview.append(["", "Anzahl"])
    for label, number in curation.counts().items():
        overview.append([label, number])
    overview.append(["Ausgewählt gesamt", len(curation.companies)])
    overview.append(["Liste gesamt", len(curation.rows)])
    overview.append(["Gmail 'Gesendet' geprüft", "ja" if curation.gmail_checked else "nein"])
    for sheet in (chosen, left_out, overview):
        for cell in sheet[1]:
            cell.font = Font(bold=True)
        sheet.freeze_panes = "A2"
        for i, column in enumerate(sheet.columns, 1):
            width = max(len(str(c.value or "")) for c in list(column)[:200]) + 2
            sheet.column_dimensions[get_column_letter(i)].width = min(45, max(10, width))
    chosen.auto_filter.ref = chosen.dimensions
    left_out.auto_filter.ref = left_out.dimensions
    book.save(target)


def write_curated_csv(curation: Curation, target: Path) -> None:
    """The chosen companies in the original format (+ choice columns) -
    usable again as input for "Run from CSV"."""
    original = list(curation.rows[0].keys()) if curation.rows else []
    with open(target, "w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.writer(fh, delimiter=";")
        writer.writerow(original + ["prioritaet", "grund"])
        for c in curation.companies:
            row = dict(curation.rows[c.row_index])
            row["email"] = c.email                     # the chosen best address
            writer.writerow([row.get(k, "") for k in original] + [c.priority, c.reason])


def write_selection(companies: list[Company], target: Path) -> None:
    """The chosen companies as CSV (for checking in Excel)."""
    with open(target, "w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.writer(fh, delimiter=";")
        writer.writerow(["prioritaet", "grund", "name", "email", "strasse", "plz_ort", "anrede", "empfaengerzeile",
                         "typ", "beginn", "weitere_emails"])
        for c in companies:
            writer.writerow([c.priority, c.reason, c.name, c.email, c.street, c.city, c.anrede, c.line2, c.kind,
                             c.beginn, " ".join(c.other_emails)])


# --------------------------------------------------------------------------
# Files of the HTML app and the PDF
# --------------------------------------------------------------------------

class AssetError(Exception):
    pass


def load_assets(html_path: Path) -> dict[str, Any]:
    """Fonts, base.pdf, Pflege CV, signature and sent list embedded in
    Bewerbungs_App.html (const DATA = {...})."""
    import base64
    try:
        text = Path(html_path).read_text(encoding="utf-8")
    except OSError as exc:
        raise AssetError(f"Bewerbungs_App.html nicht lesbar: {exc}") from exc
    marker = text.find("const DATA=")
    if marker < 0:
        raise AssetError("In Bewerbungs_App.html fehlen die eingebetteten Dateien (const DATA).")
    start = text.index("{", marker)
    end = text.index("};", start) + 1
    data = json.loads(text[start:end])
    try:
        return {"font": base64.b64decode(data["font"]), "bold": base64.b64decode(data["bold"]),
                "base": base64.b64decode(data["base"]), "cv": base64.b64decode(data["cvPflege"]),
                "sig": base64.b64decode(data["sig"]), "sent": list(data.get("sent", []))}
    except KeyError as exc:
        raise AssetError(f"In Bewerbungs_App.html fehlt {exc}.") from exc


_FONTS_READY: set[int] = set()


def _register_fonts(assets: dict[str, Any]) -> None:
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    key = id(assets)
    if key in _FONTS_READY:
        return
    pdfmetrics.registerFont(TTFont("Carlito", io.BytesIO(assets["font"])))
    pdfmetrics.registerFont(TTFont("Carlito-Bold", io.BytesIO(assets["bold"])))
    _FONTS_READY.add(key)


def _wrap(text: str, font: str, size: float, width: float) -> list[str]:
    from reportlab.pdfbase import pdfmetrics
    out, cur = [], ""
    for word in text.replace("Online-", "Online- ").split(" "):
        candidate = (cur + ("" if cur.endswith("Online-") else " ") + word).strip()
        if pdfmetrics.stringWidth(candidate, font, size) <= width:
            cur = candidate
        else:
            out.append(cur)
            cur = word
    out.append(cur)
    return out


class LetterTooLong(Exception):
    pass


def build_pdf(company: Company, assets: dict[str, Any], today: date | None = None) -> bytes:
    """Anschreiben, CV, certificates (base.pdf pages 3-6) - letter and layout
    of the Pflege PDF of Bewerbungs_App.html, Anschreiben first."""
    from pypdf import PdfReader, PdfWriter
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfgen import canvas

    _register_fonts(assets)
    width, height, left, right, shift = 595.3, 841.9, 85.08, 510.3, 30
    buffer = io.BytesIO()
    page = canvas.Canvas(buffer, pagesize=(width, height))

    def line(x: float, top: float, text: str, font: str = "Carlito", size: float = 11, align_right: bool = False):
        y = height - (top - shift + 11.52)
        page.setFont(font, size)
        if align_right:
            page.drawString(right - pdfmetrics.stringWidth(text, font, size), y, text)
        else:
            page.drawString(x, y, text)

    for i, text in enumerate(SENDER):
        line(0, 70.07 + 13.44 * i, text, align_right=True)
    # Recipient block: long names are wrapped, empty lines left out.
    recipient = _wrap(company.name, "Carlito", 11, right - left) + [company.line2, company.street, company.city]
    recipient = [t for t in recipient if t.strip()]
    if len(recipient) > 5:
        raise LetterTooLong("Empfängerblock zu lang")
    for i, text in enumerate(recipient):
        line(left, 137.15 + 13.44 * i, text)
    line(0, 190.9, (today or date.today()).strftime("%d.%m.%Y"), align_right=True)
    y = 238.77
    for text in _wrap(f"{SUBJECT} {company.beginn}", "Carlito-Bold", 12.5, right - left):
        line(left, y + 2.25, text, "Carlito-Bold", 12.5)
        y += 17.04
    top = y + (293.63 - 238.77 - 2 * 17.04)
    line(left, top, company.anrede)
    y = top + 22
    for paragraph in PARAGRAPHS:
        for text in _wrap(paragraph, "Carlito", 11, right - left + 0.5):
            line(left, y, text)
            y += 12
        y += 8
    y -= 8
    line(left, y + 20.04, "Mit freundlichen Grüßen")
    page.drawImage(ImageReader(io.BytesIO(assets["sig"])), left + 7.53, height - (y - shift + 20.04 + 14 + 29.1) + 5.56,
                   86.7, 29.1, mask="auto")
    end = y + 20.04 + 14 + 29.1
    anlagen = end + 10
    line(left, anlagen, "Anlagen", "Carlito-Bold")
    for item in ANLAGEN:                  # one per line, with a dash
        anlagen += 13
        line(left, anlagen, f"– {item}")
    if anlagen + 12 - shift > height - 30:
        raise LetterTooLong("Anschreiben passt nicht auf eine Seite")
    page.save()

    writer = PdfWriter()
    writer.add_page(PdfReader(io.BytesIO(buffer.getvalue())).pages[0])   # 1. Anschreiben
    writer.add_page(PdfReader(io.BytesIO(assets["cv"])).pages[0])        # 2. Lebenslauf
    base = PdfReader(io.BytesIO(assets["base"]))
    for index in (3, 4, 5, 6):
        writer.add_page(base.pages[index])
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def safe_name(name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", name).strip().rstrip(".")
    cleaned = re.sub(r"\s+", "_", cleaned)
    return cleaned[:90] or "Firma"


def pdf_path(folder: Path, company: Company) -> Path:
    base = folder / f"Amine_Haouam_Ausbildung_{JOB_TITLE}_{safe_name(company.name)}.pdf"
    path, n = base, 2
    while path.exists():
        path = base.with_name(f"{base.stem}_{n}.pdf")
        n += 1
    return path


def mail_body(company: Company) -> str:
    return (f"{company.anrede}\n\ngerne möchte ich mich um einen Ausbildungsplatz zum {JOB_TITLE} (m/w/d) bei "
            f"{company.name} bewerben.\n\nIm Anhang finden Sie meine vollständigen Bewerbungsunterlagen als PDF-Datei."
            "\n\nIch freue mich auf die Möglichkeit, mich Ihnen in einem Online-Vorstellungsgespräch persönlich "
            "vorzustellen.\n\nMit freundlichen Grüßen\nAmine Haouam")


def check_pdf(data: bytes) -> str | None:
    from pypdf import PdfReader
    if len(data) > MAX_PDF_BYTES:
        return f"PDF zu groß ({len(data) // 1024 // 1024} MB)"
    pages = len(PdfReader(io.BytesIO(data)).pages)
    if pages != PAGES:
        return f"PDF hat {pages} statt {PAGES} Seiten"
    return None


# --------------------------------------------------------------------------
# Runner (same step interface as bulk_runner.BulkRunner -> Bulk tab)
# --------------------------------------------------------------------------

from bulk_runner import (DRY, NO_DRAFT, NOT_READY, PENDING, PROBLEM, SENT, STATE_TEXT,  # noqa: E402
                         BulkItem, StepResult)

ALREADY, INVALID = "already", "invalid"
STATE_TEXT.update({ALREADY: "schon beworben", INVALID: "ungültig"})


@dataclass
class CsvItem(BulkItem):
    data: Company | None = None


class CsvRunner:
    """Builds and sends one application per step."""

    def __init__(self, gmail, db, settings: dict[str, Any], csv_path: Path, html_path: Path,
                 priorities: Iterable[str] = PRIORITIES, clock: Callable[[], float] = time.time):
        from attachment_manager import AttachmentManager
        self.gmail, self.db, self.settings, self.clock = gmail, db, settings, clock
        self.csv_path, self.html_path = Path(csv_path), Path(html_path)
        self.priorities = set(priorities)
        self.manager = AttachmentManager(gmail, db)
        self.items: list[CsvItem] = []
        self.position = 0
        self.assets: dict[str, Any] | None = None
        self.skipped_at_start: dict[str, list[str]] = {}
        self.out_dir: Path | None = None
        self._errors_in_row = 0
        self._drafts_by_address: dict[str, Any] = {}

    # the Bulk tab calls these two at the start
    def scan(self, folder: Path) -> int:
        self.assets = load_assets(self.html_path)
        self.out_dir = Path(folder) / "sent_pdfs"
        self.out_dir.mkdir(parents=True, exist_ok=True)
        companies, self.skipped_at_start = select_companies(read_csv(self.csv_path), self.assets["sent"])
        self.items = [CsvItem(path=Path(c.name), company=c.name, recipient=c.email, data=c)
                      for c in companies if c.priority in self.priorities]
        self.position = 0
        return len(self.items)

    def load_drafts(self, progress=None) -> int:
        """Existing drafts by recipient (a draft left by an interrupted run is
        used again instead of creating a second one)."""
        infos, _ = self.gmail.fetch_all_drafts(max_drafts=20000, progress=progress)
        self._drafts_by_address = {}
        for info in infos:
            for _kind, _name, address in info.recipients:
                if info.subject.startswith(SUBJECT):
                    self._drafts_by_address[address.lower()] = info
        return len(infos)

    # same helpers as BulkRunner
    @property
    def delay_seconds(self) -> float:
        return max(0.0, float(self.settings.get("bulk_delay_seconds", 20)))

    @property
    def daily_limit(self) -> int:
        return max(1, int(self.settings.get("bulk_daily_limit", 400)))

    @property
    def done(self) -> bool:
        return self.position >= len(self.items)

    def counts(self) -> dict[str, int]:
        result = {state: 0 for state in STATE_TEXT}
        for item in self.items:
            result[item.state] += 1
        return result

    def retry_skipped(self) -> int:
        again = [i for i in self.items if i.state in (PROBLEM, NOT_READY, NO_DRAFT)]
        for item in again:
            item.state, item.detail = PENDING, ""
        self.items = [i for i in self.items if i.state != PENDING] + again
        self.position = len(self.items) - len(again)
        return len(again)

    def next_delay(self) -> float:
        base = self.delay_seconds
        return base + random.uniform(0, base * 0.3) if base else 0.0

    def limit_wait(self) -> float:
        now = datetime.fromtimestamp(self.clock(), tz=timezone.utc)
        sent = self.db.sent_times_since((now - timedelta(hours=24)).isoformat(timespec="seconds"))
        if len(sent) < self.daily_limit:
            return 0.0
        oldest = datetime.fromisoformat(sent[len(sent) - self.daily_limit])
        return max(60.0, (oldest + timedelta(hours=24) - now).total_seconds() + 60)

    def sent_last_24h(self) -> int:
        now = datetime.fromtimestamp(self.clock(), tz=timezone.utc)
        return len(self.db.sent_times_since((now - timedelta(hours=24)).isoformat(timespec="seconds")))

    def step(self, dry_run: bool) -> StepResult:
        if self.done:
            return StepResult(None)
        item = self.items[self.position]
        result = self._handle(item, dry_run)
        if not result.retry_same:
            self.position += 1
            item.finished_at = datetime.now().strftime("%H:%M:%S")
        return result

    def _skip(self, item: CsvItem, state: str, detail: str) -> StepResult:
        item.state, item.detail = state, detail
        return StepResult(item)

    def _error_pause(self, item: CsvItem, reason: str, base: float) -> StepResult:
        self._errors_in_row += 1
        if self._errors_in_row > 6:
            self._errors_in_row = 0
            return StepResult(item, retry_same=True, stop_reason=f"{reason} - mehrmals hintereinander.")
        wait = min(base * 2 ** (self._errors_in_row - 1), 900)
        item.detail = f"{reason} - neuer Versuch in {int(wait)} s"
        return StepResult(item, retry_same=True, pause_seconds=wait)

    def _handle(self, item: CsvItem, dry_run: bool) -> StepResult:
        from attachment_manager import SEND_UNKNOWN, AttachError, DuplicateAttachmentError
        from database import STATUS_DRY_RUN, STATUS_FAILED, STATUS_SUCCESS
        from file_scanner import PdfFile, sha256_of_file
        from gmail_client import GmailApiError, GmailAuthError, GmailError, GmailNetworkError
        company = item.data
        assert company is not None and self.out_dir is not None and self.assets is not None
        # Never twice: this app's history, then Gmail "Sent" (whole organisation).
        if self.db.sent_to_address(company.email):
            return self._skip(item, ALREADY, "laut Verlauf dieser App schon gesendet")
        try:
            if self.gmail.sent_to(domain_key(company.email)):
                return self._skip(item, ALREADY, f"in Gmail 'Gesendet' gibt es schon eine Mail an {domain_key(company.email)}")
        except GmailAuthError as exc:
            return StepResult(item, retry_same=True, stop_reason=f"Gmail-Anmeldung: {exc}", auth_problem=True)
        except GmailNetworkError as exc:
            return self._error_pause(item, f"Verbindungsproblem ({exc})", base=20)
        except GmailApiError as exc:
            return self._stop_or_skip(item, exc)
        # Anschreiben + PDF
        try:
            data = build_pdf(company, self.assets)
        except LetterTooLong as exc:
            return self._skip(item, INVALID, str(exc))
        problem = check_pdf(data)
        if problem:
            return self._skip(item, INVALID, problem)
        path = pdf_path(self.out_dir, company)
        path.write_bytes(data)
        item.path = path
        st = path.stat()
        pdf = PdfFile(path=path, size=st.st_size, mtime=st.st_mtime, sha256=sha256_of_file(path))
        item.draft_subject = SUBJECT
        if dry_run:
            item.state, item.detail = DRY, f"PDF erstellt ({path.name}); würde an {company.email} gesendet"
            return StepResult(item)
        # Draft (or the one an interrupted run left), attach this exact file, send.
        try:
            draft = self._drafts_by_address.get(company.email)
            if draft is None:
                draft = self.gmail.get_draft_info(self.gmail.create_draft(company.email, SUBJECT, mail_body(company)))
            plan = self.manager.prepare(pdf, company.name, draft)
            outcome = self.manager.execute(plan, dry_run=False, send=True)
        except DuplicateAttachmentError as exc:
            return self._skip(item, PROBLEM, str(exc))
        except GmailAuthError as exc:
            return StepResult(item, retry_same=True, stop_reason=f"Gmail-Anmeldung: {exc}", auth_problem=True)
        except GmailNetworkError as exc:
            return self._error_pause(item, f"Verbindungsproblem ({exc})", base=20)
        except GmailApiError as exc:
            return self._stop_or_skip(item, exc)
        except (AttachError, GmailError) as exc:
            return self._skip(item, PROBLEM, str(exc))
        self._errors_in_row = 0
        self._drafts_by_address.pop(company.email, None)
        if outcome.status == STATUS_DRY_RUN:
            item.state, item.detail = DRY, outcome.message
            return StepResult(item)
        if outcome.status == STATUS_SUCCESS and outcome.sent:
            item.state, item.detail = SENT, f"an {company.email} ({PRIORITY_TEXT[company.priority]})"
            return StepResult(item)
        if outcome.status == STATUS_FAILED:
            return self._error_pause(item, f"nicht angehängt: {outcome.message}", base=20)
        item.state, item.detail = PROBLEM, outcome.message
        if outcome.send_status == SEND_UNKNOWN:
            return StepResult(item, stop_reason="Senden mit unklarem Ergebnis - bitte 'Gesendet' prüfen, dann 'Weiter'.")
        return StepResult(item)

    def _stop_or_skip(self, item: CsvItem, exc) -> StepResult:
        text = f"{exc} {getattr(exc, 'reason', '')}".lower()
        if exc.status == 429 or "rate" in text or "quota" in text or "limit" in text:
            return StepResult(item, retry_same=True, stop_reason=f"Gmail-Limit/Kontingent: {exc}")
        return self._skip(item, PROBLEM, str(exc))


def main(argv: list[str] | None = None) -> int:
    """python pflege_csv.py <liste.csv> <Bewerbungs_App.html> [auswahl.csv]
    -> writes the chosen companies (no e-mail is sent)."""
    import sys
    args = argv if argv is not None else sys.argv[1:]
    if len(args) < 2:
        print(main.__doc__)
        return 2
    sent = load_assets(Path(args[1]))["sent"]
    companies, skipped = select_companies(read_csv(Path(args[0])), sent)
    if len(args) > 2:
        write_selection(companies, Path(args[2]))
    counts = {p: sum(1 for c in companies if c.priority == p) for p in PRIORITIES}
    print(f"{len(companies)} Firmen: " + ", ".join(f"{p} {n}" for p, n in counts.items()))
    for reason, names in skipped.items():
        print(f"  ausgelassen - {reason}: {len(names)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
