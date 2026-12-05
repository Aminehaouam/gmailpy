"""Run from CSV (Pflegefachmann): company choice, PDF, draft, attach, send."""

import base64
import io
import json

import pytest

pytest.importorskip("reportlab")
pytest.importorskip("pypdf")

from pflege_csv import (ALREADY, CsvRunner, build_pdf, check_pdf, mail_body, pdf_path,  # noqa: E402
                        select_companies)

FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
BOLD = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"


def _pdf(pages):
    from reportlab.pdfgen import canvas
    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    for i in range(pages):
        c.drawString(100, 700, f"Seite {i}")
        c.showPage()
    c.save()
    return buf.getvalue()


def _png():
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGBA", (40, 14), (0, 0, 0, 255)).save(buf, "PNG")
    return buf.getvalue()


@pytest.fixture
def html(tmp_path):
    b64 = lambda data: base64.b64encode(data).decode()   # noqa: E731
    data = {"font": b64(open(FONT, "rb").read()), "bold": b64(open(BOLD, "rb").read()), "base": b64(_pdf(7)),
            "cvPflege": b64(_pdf(1)), "cvOhne": "", "sig": b64(_png()), "elektro": [], "used": [],
            "sent": ["bewerbung@schon-beworben.de"]}
    path = tmp_path / "Bewerbungs_App.html"
    path.write_text("<html><script>const DATA=" + json.dumps(data) + ";</script></html>", encoding="utf-8")
    return path


HEADER = "name;type;address;website;email;contact;evidence;ad_title;ad_url;ad_start;score;other_emails;osm_email"
ROWS = [
    "Pflegeheim Sonne;Pflegeheim;Hauptstr. 1, 70173 Stuttgart;;bewerbung@sonne-pflege.de;Frau Petra Klein (Heimleitung);unknown;;;;5;;",
    "Klinikum Nord;Krankenhaus;Ring 2, 69117 Heidelberg;;info@klinikum-nord.de;;yes;;;;8;ausbildung@klinikum-nord.de;",
    "Klinikum Nord Haus B;Krankenhaus;Ring 4, 69117 Heidelberg;;haus-b@klinikum-nord.de;;yes;;;;3;;",
    "Seniorenresidenz Anzeige;Pflegeheim;Weg 3, 79098 Freiburg;;karriere@residenz-a.de;;unknown;Ausbildung Pflegefachmann 2028;https://x;2028-10-01;9;;",
    "Betreutes Wohnen Linde;Betreutes Wohnen;;;;;unknown;;;;0;;linde@web.de",
    "Apotheke am Markt;Apotheke;Markt 1, 70173 Stuttgart;;info@apo.de;;unknown;;;;0;;",
    "Haus Alt;Pflegeheim;Alte Str. 1, 70173 Stuttgart;;info@schon-beworben.de;;yes;;;;0;;",
    "Ohne Mail;Pflegeheim;Str. 5, 70173 Stuttgart;;;;yes;;;;0;;",
    "DRK Tagespflege;Tagespflege;Str. 6, 68159 Mannheim;;rettsan-ausbildung@drk-ma.de;;unknown;;;;0;personal@drk-ma.de;",
]


def rows():
    keys = HEADER.split(";")
    return [dict(zip(keys, line.split(";"))) for line in ROWS]


def test_broad_company_choice():
    companies, skipped = select_companies(rows(), sent=["bewerbung@schon-beworben.de"])
    by_name = {c.name: c for c in companies}
    assert by_name["Seniorenresidenz Anzeige"].priority == "A" and by_name["Seniorenresidenz Anzeige"].beginn == "2028"
    nord = by_name["Klinikum Nord"]
    assert nord.priority == "B" and "Klinikum Nord Haus B" not in by_name          # one per organisation
    assert by_name["Pflegeheim Sonne"].priority == "C"
    assert by_name["Pflegeheim Sonne"].anrede == "Sehr geehrte Frau Klein,"
    assert by_name["Pflegeheim Sonne"].line2 == "z. Hd. Frau Petra Klein | Heimleitung"
    assert by_name["Betreutes Wohnen Linde"].priority == "D" and by_name["Betreutes Wohnen Linde"].email == "linde@web.de"
    assert by_name["DRK Tagespflege"].email == "personal@drk-ma.de"                 # not the Rettungsdienst address
    assert "Apotheke am Markt" in skipped["kein Pflege-Arbeitgeber"]
    assert "Haus Alt" in skipped["schon beworben"] and "Ohne Mail" in skipped["ohne E-Mail"]
    assert [c.priority for c in companies] == sorted(c.priority for c in companies)


def test_pdf_has_six_pages_and_mail_text(html, tmp_path):
    from pflege_csv import load_assets
    assets = load_assets(html)
    company = select_companies(rows())[0][0]
    data = build_pdf(company, assets)
    assert check_pdf(data) is None
    from pypdf import PdfReader
    pages = [page.extract_text() for page in PdfReader(io.BytesIO(data)).pages]
    assert "Mit freundlichen" in pages[0]                                         # Anschreiben first
    assert "Seite 0" in pages[1] and "Seite 3" in pages[2] and "Seite 6" in pages[5]   # CV, then certificates
    first = pdf_path(tmp_path, company)
    first.write_bytes(data)
    assert pdf_path(tmp_path, company).name.endswith("_2.pdf")                   # never overwritten
    assert f"bei {company.name} bewerben." in mail_body(company)


def test_run_from_csv_builds_drafts_and_sends(gmail, db, config, backend, folder, html, tmp_path):
    csv_file = tmp_path / "liste.csv"
    csv_file.write_text(HEADER + "\n" + "\n".join(ROWS) + "\n", encoding="utf-8-sig")
    backend.earlier_sent.append("someone@residenz-a.de")                        # Gmail "Sent" knows it
    config.data["bulk_delay_seconds"] = 0
    runner = CsvRunner(gmail, db, config.data, csv_file, html, priorities="ABCD")
    total = runner.scan(folder)
    runner.load_drafts()
    while not runner.done:
        runner.step(False)
    counts = runner.counts()
    assert counts["sent"] == total - 1 and counts[ALREADY] == 1
    assert len(backend.created) == len(backend.sent) == total - 1
    for item in backend.sent:
        assert b"Amine_Haouam_Ausbildung_Pflegefachmann_" in item["raw"]
    assert all(p.parent.name == "sent_pdfs" for p in (i.path for i in runner.items if i.state == "sent"))
    # A second run sends nothing again.
    again = CsvRunner(gmail, db, config.data, csv_file, html)
    again.scan(folder)
    again.load_drafts()
    while not again.done:
        again.step(False)
    assert again.counts()["sent"] == 0 and len(backend.sent) == total - 1


def test_dry_run_builds_pdfs_but_sends_nothing(gmail, db, config, backend, folder, html, tmp_path):
    csv_file = tmp_path / "liste.csv"
    csv_file.write_text(HEADER + "\n" + ROWS[0] + "\n", encoding="utf-8-sig")
    runner = CsvRunner(gmail, db, config.data, csv_file, html, priorities="C")
    runner.scan(folder)
    runner.load_drafts()
    runner.step(True)
    assert runner.items[0].state == "dry_run" and runner.items[0].path.exists()
    assert backend.created == [] and backend.sent == []


def test_folder_watcher_ignores_sent_pdfs(gmail, db, config, folder):
    from auto_sender import AutoSender
    sender = AutoSender(gmail, db, config.data)
    (folder / "sent_pdfs").mkdir()
    (folder / "sent_pdfs" / "Amine_Haouam_Ausbildung_Pflegefachmann_X.pdf").write_bytes(b"%PDF-1.4 x %%EOF")
    assert sender.latest_pdf(folder) is None


def test_curation_checks_gmail_and_writes_excel(tmp_path):
    from openpyxl import load_workbook
    from pflege_csv import GMAIL_SENT, curate, read_csv, write_curated_csv, write_workbook
    data = rows()
    checked = []

    def sent_check(key):
        checked.append(key)
        return key == "klinikum-nord.de"            # written to outside the app
    curation = curate(data, sent=["bewerbung@schon-beworben.de"], sent_check=sent_check)
    names = {c.name for c in curation.companies}
    assert "Klinikum Nord" not in names and curation.gmail_checked
    assert GMAIL_SENT in curation.row_reasons.values()
    assert len(curation.companies) + len(curation.row_reasons) == len(data)     # every row accounted for
    write_workbook(curation, tmp_path / "k.xlsx")
    book = load_workbook(tmp_path / "k.xlsx")
    assert book["Auswahl"].max_row - 1 == len(curation.companies)
    assert book["Ausgelassen"].max_row - 1 == len(curation.row_reasons)
    write_curated_csv(curation, tmp_path / "k.csv")
    again, _ = select_companies(read_csv(tmp_path / "k.csv"))             # usable as input again
    assert {c.name for c in again} == names


def test_curation_without_gmail():
    from pflege_csv import curate
    curation = curate(rows(), sent_check=None)
    assert not curation.gmail_checked and curation.companies
