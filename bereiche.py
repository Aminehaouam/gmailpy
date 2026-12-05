"""
bereiche.py - Application areas ("Bereiche"): Pflege, Elektroniker,
Gastronomie ... each with its OWN letter and base files.

Every Bereich lives in the app's data folder:

    <data>\\bereiche\\<key>\\bereich.json     job title, subject, letter text,
                                             Anlagen, company rules
    <data>\\bereiche\\<key>\\basis.pdf        the Bereich's own base file: the whole
                                             application WITHOUT the Anschreiben
                                             (CV, certificates ... in its order)
    <data>\\bereiche\\<key>\\unterschrift.png signature (with transparency)

The Anschreiben is built for each company and inserted at the Bereich's
position (default: page 1).

The app manages these files itself (tab "Bereiche": buttons to replace them,
text fields for the letter).  On first start it imports your files
automatically - from Bewerbungs_App.html or from a "Bewerbungs_Bereiche*.zip"
package - when it finds one on the Desktop, in Desktop\\bewsystem, Downloads
or Documents.  Personal files are never part of the program itself.

The fonts (Carlito, SIL Open Font License) ship with the app in assets\\fonts.
"""

from __future__ import annotations

import base64
import io
import json
import logging
import re
import shutil
import zipfile
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

APP_DIR = Path(__file__).resolve().parent
FONT_DIR = APP_DIR / "assets" / "fonts"
SENDER = ["Amine Haouam", "Cité El Zouhour 1", "12017 Tébessa", "Algerien"]
BODY = ("{anrede}\n\ngerne möchte ich mich um einen Ausbildungsplatz zum {titel} (m/w/d) bei {firma} bewerben.\n\n"
        "Im Anhang finden Sie meine vollständigen Bewerbungsunterlagen als PDF-Datei.\n\n"
        "Ich freue mich auf die Möglichkeit, mich Ihnen in einem Online-Vorstellungsgespräch persönlich "
        "vorzustellen.\n\nMit freundlichen Grüßen\nAmine Haouam")
FILES = {"basis": "basis.pdf", "unterschrift": "unterschrift.png"}

ELEKTRO_FACH = ["Energie- und Gebäudetechnik", "Betriebstechnik", "Automatisierungstechnik",
                "Automatisierungs- und Systemtechnik", "Geräte und Systeme", "Maschinen und Antriebstechnik",
                "Gebäudesystemintegration", "Gebäude- und Infrastruktursysteme", "Informations- und Systemtechnik"]


@dataclass
class Bereich:
    key: str
    name: str                                  # shown in the app
    file_word: str                             # Amine_Haouam_Ausbildung_<file_word>_<Firma>.pdf
    titel: str                                 # "Pflegefachmann", "Elektroniker für {fach}"
    subject: str = "Bewerbung um einen Ausbildungsplatz zum {titel} (m/w/d) {beginn}"
    mail_subject: str = "Bewerbung um einen Ausbildungsplatz zum {titel} (m/w/d)"
    paragraphs: list[str] = field(default_factory=list)   # after the salutation; may use {fach} {firma} {ort}
    anlagen: list[str] = field(default_factory=list)
    date_prefix: str = ""                      # "Tébessa, " before the date
    shift: float = 30.0                        # letter layout (as in Bewerbungs_App.html)
    gap: float = 8.0
    subject_size: float = 12.5
    core_types: str = ""                       # regex: companies of this kind get priority C
    exclude: str = ""                          # regex: companies that never fit
    letter_position: int = 1                   # page of the Anschreiben in the PDF (1 = first)
    folder: str = ""                           # set when loaded

    # -- files ------------------------------------------------------------
    @property
    def path(self) -> Path:
        return Path(self.folder)

    def file(self, kind: str) -> Path:
        return self.path / FILES[kind]

    def status(self) -> dict[str, str]:
        """What is there and what is missing (for the Bereiche tab)."""
        from pypdf import PdfReader
        result = {}
        for kind in FILES:
            path = self.file(kind)
            if not path.exists():
                result[kind] = "fehlt"
            elif kind == "basis":
                try:
                    result[kind] = f"{len(PdfReader(str(path)).pages)} Seiten"
                except Exception:
                    result[kind] = "nicht lesbar"
            else:
                result[kind] = "ok"
        result["text"] = f"{len(self.paragraphs)} Absätze" if self.paragraphs else "fehlt"
        return result

    @property
    def ready(self) -> bool:
        return all(v not in ("fehlt", "nicht lesbar") for v in self.status().values())

    def save(self) -> None:
        self.path.mkdir(parents=True, exist_ok=True)
        data = {k: v for k, v in asdict(self).items() if k != "folder"}
        (self.path / "bereich.json").write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    def set_file(self, kind: str, source: Path) -> None:
        """Copy a chosen file into the Bereich (PNG/JPG for the signature)."""
        self.path.mkdir(parents=True, exist_ok=True)
        if kind == "unterschrift" and Path(source).suffix.lower() != ".png":
            from PIL import Image
            Image.open(source).convert("RGBA").save(self.file(kind), "PNG")
        else:
            shutil.copyfile(source, self.file(kind))


def default_bereiche() -> list[Bereich]:
    from pflege_csv import ANLAGEN, CORE_TYPES, NOT_CARE, PARAGRAPHS
    return [
        Bereich("pflege", "Pflegefachmann", "Pflegefachmann", "Pflegefachmann", paragraphs=list(PARAGRAPHS),
                anlagen=list(ANLAGEN), core_types=CORE_TYPES.pattern, exclude=NOT_CARE.pattern),
        Bereich("elektroniker", "Elektroniker", "Elektroniker", "Elektroniker für {fach}",
                subject="Bewerbung um eine Ausbildung zum Elektroniker für {fach} (m/w/d) in {ort} ab {beginn}",
                paragraphs=[], anlagen=[], date_prefix="Tébessa, ", shift=0, gap=12, subject_size=14,
                core_types=r"elektro|elektrik|elektrotechnik|gebäudetechnik|energie|anlagenbau|automatisierung|"
                           r"stadtwerke|netz|industrie",
                exclude=r"informationselektronik"),
        Bereich("gastronomie", "Gastronomie / Hotel", "Gastronomie",
                "Fachmann für Restaurants und Veranstaltungsgastronomie", paragraphs=[], anlagen=[],
                core_types=r"hotel|restaurant|gasthof|gasthaus|landgasthof|catering|systemgastronomie|brauhaus|"
                           r"wirtshaus|eventlocation|kantine",
                exclude=r"imbiss|lieferdienst|bäckerei|metzgerei"),
    ]


class BereichStore:
    """All Bereiche of the data folder (built-in ones are created on first use)."""

    def __init__(self, root: Path):
        self.root = Path(root) / "bereiche"
        self.root.mkdir(parents=True, exist_ok=True)
        for default in default_bereiche():
            target = self.root / default.key / "bereich.json"
            if not target.exists():
                default.folder = str(self.root / default.key)
                default.save()

    def all(self) -> list[Bereich]:
        result = []
        for folder in sorted(p for p in self.root.iterdir() if (p / "bereich.json").exists()):
            try:
                data = json.loads((folder / "bereich.json").read_text(encoding="utf-8"))
                known = {f for f in Bereich.__dataclass_fields__}
                bereich = Bereich(**{k: v for k, v in data.items() if k in known})
                bereich.folder = str(folder)
                result.append(bereich)
            except (OSError, ValueError, TypeError) as exc:
                log.warning("Bereich %s not readable: %s", folder.name, exc)
        order = {b.key: i for i, b in enumerate(default_bereiche())}
        return sorted(result, key=lambda b: (order.get(b.key, 99), b.name))

    def get(self, key: str) -> Bereich | None:
        return next((b for b in self.all() if b.key == key), None)

    def create(self, name: str) -> Bereich:
        key = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_") or "bereich"
        word = re.sub(r"[^A-Za-z]", "", name.title()) or "Bewerbung"
        bereich = Bereich(key, name, word, name, folder=str(self.root / key))
        bereich.save()
        return bereich

    # -- automatic import ------------------------------------------------
    def sent_list(self) -> list[str]:
        path = self.root / "bereits_gesendet.txt"
        try:
            return [s.strip() for s in path.read_text(encoding="utf-8").splitlines() if s.strip()]
        except OSError:
            return []

    def import_html(self, html_path: Path) -> list[str]:
        """Take CV, certificates, signature, sent list (and the Elektroniker
        texts) from Bewerbungs_App.html.  Existing files are kept."""
        from pypdf import PdfReader, PdfWriter
        from pflege_csv import load_assets
        text = Path(html_path).read_text(encoding="utf-8")
        start = text.index("{", text.index("const DATA="))
        data = json.loads(text[start:text.index("};", start) + 1])
        assets = load_assets(html_path)
        done: list[str] = []

        def pages(pdf: bytes, indices) -> bytes:
            reader, writer = PdfReader(io.BytesIO(pdf)), PdfWriter()
            for i in indices:
                if i < len(reader.pages):
                    writer.add_page(reader.pages[i])
            out = io.BytesIO()
            writer.write(out)
            return out.getvalue()

        def joined(*parts: bytes) -> bytes:
            writer = PdfWriter()
            for part in parts:
                for page in PdfReader(io.BytesIO(part)).pages:
                    writer.add_page(page)
            out = io.BytesIO()
            writer.write(out)
            return out.getvalue()

        # The page plans of Bewerbungs_App.html: Pflege = CV + base pages 3-6
        # (Anschreiben first); Elektroniker = cover sheet, Anschreiben, CV,
        # base pages 3.. .  Each can be replaced by its own file any time.
        base = assets["base"]
        base_count = len(PdfReader(io.BytesIO(base)).pages)
        cv_elektro = base64.b64decode(data["cvOhne"]) if data.get("cvOhne") else b""
        plan = {"pflege": (joined(assets["cv"], pages(base, (3, 4, 5, 6))), 1),
                "elektroniker": (joined(pages(base, [0]), *( [cv_elektro] if cv_elektro else []),
                                        pages(base, range(3, base_count))), 2)}
        for key, (basis, position) in plan.items():
            bereich = self.get(key)
            if bereich is None:
                continue
            if not bereich.file("basis").exists():
                bereich.letter_position = position
                bereich.save()
            for kind, content in (("basis", basis), ("unterschrift", assets["sig"])):
                if content and not bereich.file(kind).exists():
                    bereich.file(kind).write_bytes(content)
                    done.append(f"{bereich.name}: {kind}")
            if key == "elektroniker" and not bereich.paragraphs and len(data.get("elektro", [])) >= 4:
                e = data["elektro"]
                bereich.paragraphs = [
                    "bei Ihnen möchte ich den Beruf des Elektronikers von Grund auf praktisch lernen. Besonders "
                    "interessiert mich die Fachrichtung {fach}. Ich möchte mein Wissen aus dem Studium im "
                    "Arbeitsalltag anwenden und dabei von erfahrenen Kollegen lernen.",
                    e[0], e[1], e[2].replace("{fach}", "{fach}"), e[3]]
                bereich.save()
                done.append("Elektroniker: Anschreiben-Text")
        sent = sorted(set(self.sent_list()) | {s.lower() for s in assets["sent"]})
        (self.root / "bereits_gesendet.txt").write_text("\n".join(sent) + "\n", encoding="utf-8")
        return done

    def import_zip(self, zip_path: Path) -> list[str]:
        """A "Bewerbungs_Bereiche*.zip" package: bereiche/<key>/basis.pdf,
        unterschrift.png, bereich.json and bereiche/bereits_gesendet.txt.
        A Bereich that already has its base file is not changed."""
        done = []
        allowed = set(FILES.values()) | {"bereich.json"}
        with zipfile.ZipFile(zip_path) as zf:
            members = [m for m in zf.namelist() if not m.endswith("/") and ".." not in Path(m).parts]
            fresh = {Path(m).parts[1] for m in members if len(Path(m).parts) == 3 and Path(m).parts[0] == "bereiche"
                     and not (self.root / Path(m).parts[1] / FILES["basis"]).exists()}
            for member in members:
                parts = Path(member).parts
                if parts == ("bereiche", "bereits_gesendet.txt"):
                    merged = set(self.sent_list()) | {s.strip().lower() for s in
                                                      zf.read(member).decode("utf-8").splitlines() if s.strip()}
                    (self.root / "bereits_gesendet.txt").write_text("\n".join(sorted(merged)) + "\n", encoding="utf-8")
                    done.append("bereits_gesendet.txt")
                    continue
                if len(parts) != 3 or parts[0] != "bereiche" or parts[2] not in allowed or parts[1] not in fresh:
                    continue
                if not re.fullmatch(r"[a-z0-9_]+", parts[1]):
                    continue
                target = self.root / parts[1] / parts[2]
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(zf.read(member))
                done.append(f"{parts[1]}: {parts[2]}")
        return done

    def auto_import(self, places: list[Path] | None = None) -> list[str]:
        """Look for Bewerbungs_App.html / Bewerbungs_Bereiche*.zip in the
        usual places and import what is still missing."""
        home = Path.home()
        places = places or [home / "Desktop" / "bewsystem", home / "Desktop", home / "Downloads",
                            home / "Documents", home / "OneDrive" / "Desktop", home / "OneDrive" / "Desktop" / "bewsystem"]
        if all(b.ready for b in self.all() if b.key in ("pflege", "elektroniker")):
            return []
        done: list[str] = []
        for place in places:
            try:
                candidates = sorted(place.glob("Bewerbungs_Bereiche*.zip")) + sorted(place.glob("Bewerbungs_App*.html"))
            except OSError:
                continue
            for candidate in candidates:
                try:
                    done += self.import_zip(candidate) if candidate.suffix == ".zip" else self.import_html(candidate)
                    log.info("Imported Bereich files from %s", candidate)
                except Exception as exc:
                    log.warning("Could not import %s: %s", candidate, exc)
        return done


# --------------------------------------------------------------------------
# The application PDF of a Bereich
# --------------------------------------------------------------------------

class LetterTooLong(Exception):
    pass


_REGISTERED = False


def _fonts() -> tuple[str, str]:
    global _REGISTERED
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    if not _REGISTERED:
        pdfmetrics.registerFont(TTFont("Carlito", str(FONT_DIR / "Carlito-Regular.ttf")))
        pdfmetrics.registerFont(TTFont("Carlito-Bold", str(FONT_DIR / "Carlito-Bold.ttf")))
        _REGISTERED = True
    return "Carlito", "Carlito-Bold"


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


def fill(template: str, values: dict[str, str]) -> str:
    return re.sub(r"\{(\w+)\}", lambda m: values.get(m.group(1), m.group(0)), template)


def build_application(bereich: Bereich, company: Any, today: date | None = None) -> bytes:
    """The Bereich's base file with the Anschreiben inserted at its position
    (letter layout of Bewerbungs_App.html).  Raises LetterTooLong if the
    letter does not fit on one page."""
    from pypdf import PdfReader, PdfWriter
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfgen import canvas
    regular, bold = _fonts()
    values = {"fach": getattr(company, "fach", "") or ELEKTRO_FACH[0], "firma": company.name,
              "ort": getattr(company, "ort", "") or company.city.split(" ", 1)[-1], "beginn": company.beginn}
    values["titel"] = fill(bereich.titel, values)
    width, height, left, right, shift = 595.3, 841.9, 85.08, 510.3, bereich.shift
    buffer = io.BytesIO()
    page = canvas.Canvas(buffer, pagesize=(width, height))

    def line(x, top, text, font=regular, size=11.0, align_right=False):
        y = height - (top - shift + 11.52)
        page.setFont(font, size)
        page.drawString(right - pdfmetrics.stringWidth(text, font, size) if align_right else x, y, text)

    for i, text in enumerate(SENDER):
        line(0, 70.07 + 13.44 * i, text, align_right=True)
    recipient = _wrap(company.name, regular, 11, right - left) + [company.line2, company.street, company.city]
    recipient = [t for t in recipient if t.strip()]
    if len(recipient) > 5:
        raise LetterTooLong("Empfängerblock zu lang")
    for i, text in enumerate(recipient):
        line(left, 137.15 + 13.44 * i, text)
    line(0, 190.9, bereich.date_prefix + (today or date.today()).strftime("%d.%m.%Y"), align_right=True)
    y = 238.77
    for text in _wrap(fill(bereich.subject, values).strip(), bold, bereich.subject_size, right - left):
        line(left, y + 2.25, text, bold, bereich.subject_size)
        y += 17.04
    top = y + (293.63 - 238.77 - 2 * 17.04)
    line(left, top, company.anrede)
    y = top + 22
    for paragraph in bereich.paragraphs:
        for text in _wrap(fill(paragraph, values), regular, 11, right - left + 0.5):
            line(left, y, text)
            y += 12
        y += bereich.gap
    y -= bereich.gap
    line(left, y + 20.04, "Mit freundlichen Grüßen")
    signature = bereich.file("unterschrift")
    page.drawImage(ImageReader(str(signature)), left + 7.53, height - (y - shift + 20.04 + 14 + 29.1) + 5.56,
                   86.7, 29.1, mask="auto")
    end = y + 20.04 + 14 + 29.1
    if bereich.anlagen:
        end += 10
        line(left, end, "Anlagen", bold)
        for item in bereich.anlagen:
            end += 13
            line(left, end, f"– {item}")
        end += 12
    if end - shift > height - 30:
        raise LetterTooLong("Anschreiben passt nicht auf eine Seite")
    page.save()
    writer = PdfWriter()
    base_pages = list(PdfReader(str(bereich.file("basis"))).pages)
    position = max(1, min(int(bereich.letter_position or 1), len(base_pages) + 1))
    for page_ in base_pages[:position - 1]:
        writer.add_page(page_)
    writer.add_page(PdfReader(io.BytesIO(buffer.getvalue())).pages[0])        # the Anschreiben
    for page_ in base_pages[position - 1:]:
        writer.add_page(page_)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def fach_of(row: dict[str, str]) -> str:
    """Elektroniker specialty from the job ad title (as Bewerbungs_App.html)."""
    t = (row.get("ad_title") or "").lower()
    for needle, fach in (("betriebstechnik", 1), ("automatisierungs- und system", 3), ("automatisierung", 2),
                         ("geräte und system", 4), ("antriebstechnik", 5), ("gebäudesystemintegration", 6),
                         ("infrastruktur", 7), ("informations- und system", 8)):
        if needle in t:
            return ELEKTRO_FACH[fach]
    return ELEKTRO_FACH[0]
