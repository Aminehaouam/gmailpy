"""Elektroniker Job (direct employment): the user's job letter, {stelle},
{konkreter_aspekt} and the Ausbildung leads that are skipped for now."""

import io
import json

import pytest

pytest.importorskip("reportlab")
pytest.importorskip("pypdf")

from bereiche import (JOB_BODY, JOB_PARAGRAPHS, BereichStore, body_template, build_application,  # noqa: E402
                      fill, letter_values, mail_text)
from firmensatz import aspekt_ok, aspekt_problem, stelle_of  # noqa: E402
from pflege_csv import (ALREADY, AUSBILDUNG_LEAD, LEAD, Company, CsvRunner, curate,  # noqa: E402
                        select_companies)
from test_pflege_csv import _pdf, _png  # noqa: E402

LONG = "Elektrotechnik Müller-Lüdenscheidt Söhne und Partner Installations- und Servicegesellschaft mbH & Co. KG"
ASPEKT = "Ihre Mitarbeitenden regelmäßig in Schulungen zu neuer Gebäudetechnik weiterbilden"


@pytest.fixture
def job(tmp_path):
    b = BereichStore(tmp_path / "data").get("elektroniker_job")
    b.file("basis").write_bytes(_pdf(10))
    b.file("unterschrift").write_bytes(_png())
    return b


def company(**kw):
    data = dict(name="Elektro Muster GmbH", email="info@elektro-muster.de", priority="A", street="Weg 1",
                city="70173 Stuttgart", ort="Stuttgart", anrede="Sehr geehrter Herr Schmidt,")
    data.update(kw)
    return Company(**data)


def letter_text(b, c):
    from pypdf import PdfReader
    return " ".join(PdfReader(io.BytesIO(build_application(b, c))).pages[0].extract_text().split())


# -- {stelle} -------------------------------------------------------------------

@pytest.mark.parametrize("title, expected", [
    ("Elektroniker (m/w/d) für Gebäudetechnik - Vollzeit", "Elektroniker (m/w/d) für Gebäudetechnik"),
    ("Elektroniker für Energie- und Gebäudetechnik (w/m/d) in Vollzeit",
     "Elektroniker für Energie- und Gebäudetechnik (m/w/d)"),
    ("Elektroniker", "Elektroniker (m/w/d)"),
    ("Servicetechniker Elektro (m|w|d) | unbefristet", "Servicetechniker Elektro (m/w/d)"),
    ("", "Elektroniker (m/w/d)"),
    ("Stellenanzeige", "Elektroniker (m/w/d)"),
    ("Ausbildung Elektroniker für Betriebstechnik", "Elektroniker (m/w/d)"),          # never "als Ausbildung"
    ("Elektroniker " + "x" * 80, "Elektroniker (m/w/d)"),
])
def test_stelle_from_the_ad_title(title, expected):
    assert stelle_of(title) == expected


# -- {konkreter_aspekt} ------------------------------------------------------------

def test_aspekt_rules():
    assert aspekt_ok(company(konkreter_aspekt=ASPEKT + ".")) == ASPEKT              # final full stop goes
    assert aspekt_ok(company(konkreter_aspekt=ASPEKT, aspekt_sicherheit="niedrig")) == ""
    assert aspekt_ok(company(konkreter_aspekt=ASPEKT, satz_status="überspringen: keine Angaben")) == ""
    for bad in ("", "zu kurz", "sondern auch Ihre Leute schulen", "Sie schulen. Sie bauen auch Anlagen",
                "Infos unter https://x.de lesen", "{x} weiterbilden und mehr", " ".join(["Wort"] * 23)):
        assert aspekt_problem(bad), bad
        assert aspekt_ok(company(konkreter_aspekt=bad)) == ""


def test_job_letter_is_the_users_text_without_a_company_aspekt(job):
    c = company(konkreter_aspekt=ASPEKT, ad_title="Elektroniker (m/w/d) - Vollzeit")
    text = letter_text(job, c)                       # 1.24: the finder's aspect is never used
    assert ASPEKT not in text and "sondern auch" not in text and "{" not in text and c.satz_used == ""
    assert "Bewerbung als Elektroniker" in text
    assert "Sehr geehrter Herr Schmidt, mein Interesse an der deutschen Elektrotechnikbranche" in text
    assert "Anabin-Datenbank mit H+ als anerkannte Hochschule eingestuft" in text
    assert "bereite mich auf den Führerschein vor" in text and "Online-Vorstellungsgesprächs" in text
    assert "Ausbildungsplatz" not in text and "Mit freundlichen Grüßen" in text
    assert ("Anlagen – Lebenslauf – ÖSD-Zertifikat B2 – Bachelorzeugnis – anabin-Auszug (Universität Guelma, "
            "Status H+) – Abiturzeugnis mit Notenübersicht – Praktikumszeugnisse") in text      # list of dashes
    assert letter_values(job, c)["konkreter_aspekt"] == ""


def test_an_own_text_with_the_placeholder_still_uses_the_aspekt(job):
    job.paragraphs = ["mein Interesse gilt Ihnen, da Sie nicht nur Technik anbieten, sondern auch {konkreter_aspekt}."]
    assert ASPEKT + "." in letter_text(job, company(konkreter_aspekt=ASPEKT))
    assert "mein Interesse gilt Ihnen." in letter_text(job, company())


def test_no_company_sentence_in_the_job_letter_or_mail(job):
    c = company(firmensatz="Mich spricht an, dass Sie Schaltanlagen für Stadtwerke bauen und warten.",
                firmensatz_kurz="Ihre Schaltanlagen sprechen mich an.", satz_status="ok", sicherheit="hoch")
    text = letter_text(job, c)
    assert "Schaltanlagen" not in text and c.satz_used == ""
    body = mail_text(job, c)                # 1.24: no company aspect in the e-mail either
    assert "Schaltanlagen" not in body and "um eine Stelle als Elektroniker bei der Elektro Muster GmbH bewerben." in body


def test_longest_case_still_fits_on_one_page(job):
    c = company(name=LONG, line2="z. Hd. Herrn Dr. Klaus-Peter Schmidt | Personalabteilung",
                street="Sehr lange Industriestraße 123", ad_title="Elektroniker für Energie- und Gebäudetechnik (m/w/d)")
    text = letter_text(job, c)
    assert "Online-Vorstellungsgesprächs" in text and "Anlagen – Lebenslauf" in text and c.satz_note == ""


def test_1_21_job_bereich_gets_the_new_letter_and_keeps_a_backup(tmp_path):
    folder = tmp_path / "data" / "bereiche" / "elektroniker_job"
    folder.mkdir(parents=True)
    (folder / "bereich.json").write_text(json.dumps({
        "key": "elektroniker_job", "name": "Elektroniker Job", "file_word": "Elektroniker_Job",
        "titel": "Elektroniker", "subject": "Bewerbung als {stelle}", "paragraphs": ["selbst geändert"],
        "job_mode": True, "job_version": 1, "anlagen_inline": True, "anlagen": ["Lebenslauf"], "anlagen_rev": 2}),
        encoding="utf-8")
    b = BereichStore(tmp_path / "data").get("elektroniker_job")
    assert not b.anlagen_inline and b.paragraphs == JOB_PARAGRAPHS and b.job_version == 4
    assert json.loads((folder / "bereich_job_v1.json").read_text(encoding="utf-8"))["paragraphs"] == ["selbst geändert"]
    b.paragraphs = ["von Hand geändert"]
    b.save()
    assert BereichStore(tmp_path / "data").get("elektroniker_job").paragraphs == ["von Hand geändert"]


def test_job_mail_has_no_ausbildung_wording(job):
    c = company(ad_title="Elektroniker (m/w/d) für Betriebstechnik")
    values = letter_values(job, c)
    assert fill(job.mail_subject, values) == "Bewerbung als Elektroniker für Betriebstechnik"
    body = mail_text(job, c)
    assert body == ("Sehr geehrter Herr Schmidt,\n\ngerne möchte ich mich um eine Stelle als Elektroniker für "
                    "Betriebstechnik bei der Elektro Muster GmbH bewerben.\n\nIm Anhang finden Sie meine "
                    "vollständigen Bewerbungsunterlagen als PDF-Datei.\n\nIch freue mich auf die Möglichkeit, mich "
                    "Ihnen in einem Online-Vorstellungsgespräch persönlich vorzustellen.\n\n"
                    "Mit freundlichen Grüßen\nAmine Haouam")
    assert body_template(BereichStore.__new__(BereichStore)) != JOB_BODY        # other Bereiche: unchanged


def test_stored_job_bereich_gets_the_new_letter_once(tmp_path):
    folder = tmp_path / "data" / "bereiche" / "elektroniker_job"
    folder.mkdir(parents=True)
    original = _pdf(3)
    (folder / "basis.pdf").write_bytes(original)
    (folder / "bereich.json").write_text(json.dumps({
        "key": "elektroniker_job", "name": "Elektroniker Job", "file_word": "Elektroniker_Job",
        "titel": "Elektroniker", "subject": "Bewerbung als {titel} (m/w/d)", "paragraphs": ["alter Jobtext"],
        "anlagen": ["Lebenslauf", "Zeugnisse"], "anlagen_rev": 2}), encoding="utf-8")
    b = BereichStore(tmp_path / "data").get("elektroniker_job")
    assert b.paragraphs == JOB_PARAGRAPHS and b.job_mode and b.subject == "Bewerbung als {stelle}"
    assert not b.anlagen_inline and b.anlagen == ["Lebenslauf", "Zeugnisse"]       # Anlagen kept, as a list
    assert (folder / "basis.pdf").read_bytes() == original
    assert "alter Jobtext" in (folder / "bereich_job_v0.json").read_text(encoding="utf-8")
    b.paragraphs = ["von Hand geändert"]
    b.save()
    assert BereichStore(tmp_path / "data").get("elektroniker_job").paragraphs == ["von Hand geändert"]


# -- Ausbildung leads ---------------------------------------------------------------

ROW = {"name": "Elektro Muster GmbH", "type": "Elektroniker", "address": "Weg 1, 70173 Stuttgart",
       "email": "info@elektro-muster.de", "ad_title": "Elektroniker (m/w/d)"}


def test_sent_list_companies_are_leads_for_jobs():
    for job_mode, reason in ((True, AUSBILDUNG_LEAD), (False, "schon beworben")):
        chosen, skipped = select_companies([dict(ROW)], sent=["bewerbung@elektro-muster.de"], job_mode=job_mode)
        assert chosen == [] and skipped[reason] == ["Elektro Muster GmbH"]
    finder = dict(ROW, satz_status="überspringen: schon beworben")
    _, skipped = select_companies([finder], job_mode=True)
    assert skipped[AUSBILDUNG_LEAD] == ["Elektro Muster GmbH"]


def test_curation_tells_ausbildung_and_job_applications_apart(job):
    def check(sent_subjects):
        def sent_to(target, ignore=(), subject=""):
            return any(target in a and subject in s for a, s in sent_subjects.items())
        return sent_to
    for subjects, reason in (({"info@elektro-muster.de": "Bewerbung um einen Ausbildungsplatz"}, AUSBILDUNG_LEAD),
                             ({"info@elektro-muster.de": "Bewerbung als Elektroniker (m/w/d)"},
                              "schon beworben (laut Gmail 'Gesendet')")):
        cur = curate([dict(ROW)], [], check(subjects), bereich=job)
        assert cur.companies == [] and cur.row_reasons[0] == reason


def _job_csv(tmp_path):
    path = tmp_path / "jobs.csv"
    keys = list(ROW)
    lines = [";".join(keys), ";".join(ROW[k] for k in keys),
             ";".join(dict(ROW, name="Neue Elektro AG", email="info@neue-elektro.de")[k] for k in keys),
             ";".join(dict(ROW, name="Slomo Personal GmbH", email="goettingen@slomo-personal.de")[k] for k in keys)]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8-sig")
    return path


def test_job_run_skips_ausbildung_leads_and_earlier_job_applications(gmail, db, config, backend, folder, job,
                                                                    tmp_path):
    backend.earlier_sent += ["bewerbung@elektro-muster.de", "goettingen@slomo-personal.de"]
    backend.earlier_sent_subjects.update({
        "bewerbung@elektro-muster.de": "Bewerbung um einen Ausbildungsplatz zum Elektroniker (m/w/d)",
        "goettingen@slomo-personal.de": "Bewerbung als Elektroniker (m/w/d)"})
    config.data["bulk_delay_seconds"] = 0
    runner = CsvRunner(gmail, db, config.data, _job_csv(tmp_path), job, priorities="ABCD")
    runner.scan(folder)
    runner.load_drafts()
    while not runner.done:
        runner.step(True)                                                    # test run: nothing is sent
    states = {i.company: (i.state, i.detail) for i in runner.items}
    assert states["Elektro Muster GmbH"][0] == LEAD and "später als Job" in states["Elektro Muster GmbH"][1]
    assert states["Slomo Personal GmbH"][0] == ALREADY                       # already applied for a JOB there
    assert states["Neue Elektro AG"][0] == "dry_run"
    assert "ohne konkreten Aspekt" in states["Neue Elektro AG"][1]
    made = sorted(p.name for p in (folder / "sent_pdfs" / "Elektroniker_Job").glob("*.pdf"))
    assert made == ["Amine_Haouam_Bewerbung_Elektroniker_Neue_Elektro_AG.pdf"]
    assert backend.sent == [] and backend.created == []


def test_web_review_shows_the_aspekt_for_jobs(job):
    import webapp
    c = company(konkreter_aspekt=ASPEKT, aspekt_quelle_url="https://elektro-muster.de/karriere",
                aspekt_sicherheit="hoch")
    shown = webapp.Controller._satz(c, True)
    assert shown["used"] == "ja" and shown["text"] == ASPEKT and shown["quelle"].endswith("/karriere")
    assert webapp.Controller._satz(company(konkreter_aspekt="zu kurz"), True)["used"] == "nein"


def test_the_date_never_has_tebessa_before_it(job):
    import re
    job.date_prefix = "Tébessa, "                                   # an old saved setting
    text = letter_text(job, company())
    assert "Tébessa, " not in text and re.search(r"\d{2}\.\d{2}\.\d{4}", text)
