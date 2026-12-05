"""Elektroniker: Anschreiben matched to each company's specialty."""

import base64
import io
import json
import re

import pytest

pytest.importorskip("reportlab")
pytest.importorskip("pypdf")

from bereiche import (ELEKTRO_FACH, ELEKTRO_GROUPS, MIGRATION_ERROR, MIGRATION_MARK, NEW_APP,  # noqa: E402
                      BereichStore, build_application, detect_fach, elektro_values, fill, group_of, letter_values)
from pflege_csv import AssetError, Company, CsvRunner, select_companies  # noqa: E402
from test_pflege_csv import HEADER, _pdf, _png  # noqa: E402

LONG = "Elektrotechnik Müller-Lüdenscheidt Söhne und Partner Installations- und Servicegesellschaft mbH & Co. KG"


def _labelled_pdf(labels):
    from reportlab.pdfgen import canvas
    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    for label in labels:
        c.drawString(100, 700, label)
        c.showPage()
    c.save()
    return buf.getvalue()


def _new_app(folder, **overrides):
    b64 = lambda d: base64.b64encode(d).decode()          # noqa: E731
    data = {"cvElektro": b64(_labelled_pdf(["CV-Elektro"])),
            "base": b64(_labelled_pdf([f"Basis {i}" for i in range(1, 12)])), "sig": b64(_png())}
    data.update(overrides)
    path = folder / NEW_APP
    path.write_text("<script>const DATA=" + json.dumps(data) + ";</script>", encoding="utf-8")
    return path


@pytest.fixture
def store(tmp_path):
    store = BereichStore(tmp_path / "data")
    _new_app(tmp_path)
    assert store.migrate_elektroniker([tmp_path])
    return store


def company(fach, name=LONG):
    return Company(name=name, email="bewerbung@firma.de", priority="A", street="Sehr lange Industriestraße 123",
                   city="70173 Stuttgart", ort="Stuttgart", fach=fach, beginn="2027",
                   anrede="Sehr geehrter Herr Schmidt,", line2="z. Hd. Herrn Dr. Klaus-Peter Schmidt | Ausbildungsleitung")


def text_of(page):
    return " ".join((page.extract_text() or "").split())


CASES = ELEKTRO_FACH + [""]


@pytest.mark.parametrize("fach", CASES, ids=[f or "NEUTRAL" for f in CASES])
def test_letter_matches_the_specialty(store, fach):
    from pypdf import PdfReader
    from bereiche import BODY
    bereich = store.get("elektroniker")
    c = company(fach)
    pdf = PdfReader(io.BytesIO(build_application(bereich, c)))                 # one page or LetterTooLong
    assert len(pdf.pages) == 9
    pages = [text_of(p) for p in pdf.pages]
    letter = pages[0]
    assert pages[1] == "CV-Elektro"
    assert pages[2:] == ["Basis 4", "Basis 6", "Basis 7", "Basis 8", "Basis 9", "Basis 10", "Basis 11"]
    titel = f"Elektroniker für {fach}" if fach else "Elektroniker"
    group = ELEKTRO_GROUPS[group_of(fach)]
    values = letter_values(bereich, c)
    subject = fill(bereich.subject, values)
    mail_subject = fill(bereich.mail_subject, values)
    body = fill(BODY, {**values, "anrede": c.anrede})
    assert subject == f"Bewerbung um eine Ausbildung zum {titel} (m/w/d) ab 2027"
    assert mail_subject == f"Bewerbung um einen Ausbildungsplatz zum {titel} (m/w/d)"
    assert f"Hiermit bewerbe ich mich um einen Ausbildungsplatz zum {titel}." in letter
    assert f"Diese Neugier möchte ich als {titel} weiterentwickeln" in letter
    assert group["reiz"] in letter and f"lernen, {group['ziel']}." in letter
    if group["praktikum"]:
        assert group["praktikum"] + " In meinen Praktika" in letter
    else:
        assert ". In meinen Praktika" in letter and "  " not in letter
    assert "Sehr geehrter Herr Schmidt," in letter
    assert re.search(r"\d{2}\.\d{2}\.\d{4}", letter) and not re.search(r"Tébessa, \d", letter)
    assert all(item in letter for item in ("Lebenslauf", "ÖSD-Zertifikat B2", "Abiturzeugnis mit Notenübersicht",
                                           "Praktikumszeugnisse"))
    assert "Bachelor" not in letter and "Studium" not in letter
    for other in ELEKTRO_FACH:                                                  # never a foreign specialty
        if other != fach:
            for text in (letter, subject, mail_subject, body):
                assert other not in text, (other, text[:80])
    if group_of(fach) != "GEB":                                                # "Gebäude" only for GEB
        for text in (letter, subject, mail_subject, body):
            assert "Gebäude" not in text
    else:
        assert "Gebäude" in letter


def test_detection_never_guesses():
    assert detect_fach("Ausbildung Elektroniker/in für Betriebstechnik 2027") == "Betriebstechnik"
    assert detect_fach("Elektroniker - Automatisierungs- und Systemtechnik") == "Automatisierungs- und Systemtechnik"
    assert detect_fach("Elektroniker Automatisierungstechnik (m/w/d)") == "Automatisierungstechnik"
    assert detect_fach("Elektroniker Energie und Gebäudetechnik") == "Energie- und Gebäudetechnik"
    assert detect_fach("Elektroniker Gebaeudesystemintegration") == "Gebäudesystemintegration"
    assert detect_fach("Elektroniker für Maschinen & Antriebstechnik") == "Maschinen und Antriebstechnik"
    assert detect_fach("Elektroniker (m/w/d)") == ""                                     # unclear
    assert detect_fach("Elektroniker Betriebstechnik oder Automatisierungstechnik") == ""  # several
    assert detect_fach("") == ""
    assert elektro_values("Quatsch")["titel"] == "Elektroniker"


def test_informationselektronik_stays_excluded(store):
    bereich = store.get("elektroniker")
    rows = [dict(zip(HEADER.split(";"), line.split(";"))) for line in (
        "Elektro Meier;Elektroinstallation;Str. 1, 70173 Stuttgart;;info@meier.de;;yes;"
        "Ausbildung Informationselektroniker 2027;https://x;;0;;",
        "Elektro Huber;Elektroinstallation;Str. 2, 70173 Stuttgart;;info@huber.de;;yes;"
        "Ausbildung Elektroniker Betriebstechnik;https://y;;0;;")]
    chosen, skipped = select_companies(rows, core_types=bereich.core_types, exclude=bereich.exclude,
                                       exclude_ad_title=bereich.exclude_ad_title)
    assert [c.name for c in chosen] == ["Elektro Huber"] and chosen[0].fach == "Betriebstechnik"
    assert "Elektro Meier" in skipped["passt nicht zum Beruf"]


def test_migration_backs_up_and_replaces_old_documents(tmp_path):
    root = tmp_path / "data"
    store = BereichStore(root)
    old = store.root / "elektroniker"
    (old / "basis.pdf").write_bytes(_pdf(10))
    (old / "bereich.json").write_text(json.dumps({"key": "elektroniker", "name": "Elektroniker", "file_word": "Elektroniker",
                                                  "titel": "Elektroniker für {fach}", "paragraphs": ["alter Text Studium"],
                                                  "letter_position": 2}), encoding="utf-8")
    (root / "token.bin").write_bytes(b"secret-token")
    (root / "client_secret.json").write_text("{}", encoding="utf-8")
    assert not store.get("elektroniker").ready                                   # blocked before the update
    _new_app(tmp_path)
    store.auto_import([tmp_path])
    elektro = store.get("elektroniker")
    assert elektro.ready and elektro.letter_position == 1 and elektro.version == 2
    assert "alter Text Studium" not in json.dumps(elektro.paragraphs)
    assert (elektro.path / MIGRATION_MARK).exists()
    backups = list(store.root.glob("elektroniker_backup_*"))
    assert len(backups) == 1 and "alter Text" in (backups[0] / "bereich.json").read_text(encoding="utf-8")
    assert (root / "token.bin").read_bytes() == b"secret-token" and (root / "client_secret.json").exists()
    # never again: a second start keeps own changes
    elektro.anlagen = ["Lebenslauf"]
    elektro.save()
    store.auto_import([tmp_path])
    assert store.get("elektroniker").anlagen == ["Lebenslauf"]


def test_failed_migration_blocks_elektroniker(gmail, db, config, folder, tmp_path):
    store = BereichStore(tmp_path / "data")
    _new_app(tmp_path, cvElektro="")                                            # broken new app
    store.auto_import([tmp_path])
    elektro = store.get("elektroniker")
    assert not elektro.ready and (elektro.path / MIGRATION_ERROR).exists()
    assert "fehlgeschlagen" in elektro.status()["update"]
    csv_file = tmp_path / "l.csv"
    csv_file.write_text(HEADER + "\nA;Elektro;Str. 1, 70173 Stuttgart;;info@a.de;;yes;;;;0;;\n", encoding="utf-8-sig")
    with pytest.raises(AssetError):
        CsvRunner(gmail, db, config.data, csv_file, elektro).scan(folder)


def test_without_the_new_app_elektroniker_stays_blocked(tmp_path):
    store = BereichStore(tmp_path / "data")
    store.auto_import([tmp_path / "empty"])
    assert not store.get("elektroniker").ready
    assert "Bewerbungs_App_neu.html" in store.get("elektroniker").status()["update"]


def test_corrected_specialty_is_used_for_letter_and_mail(gmail, db, config, backend, folder, store, tmp_path):
    csv_file = tmp_path / "l.csv"
    csv_file.write_text(HEADER + "\nElektro A;Elektroinstallation;Str. 1, 70173 Stuttgart;;bewerbung@a.de;;yes;"
                        "Ausbildung Elektroniker (m/w/d);https://x;;0;;\n", encoding="utf-8-sig")
    config.data["bulk_delay_seconds"] = 0
    runner = CsvRunner(gmail, db, config.data, csv_file, store.get("elektroniker"),
                       fach_overrides={"bewerbung@a.de": "Betriebstechnik"})
    runner.scan(folder)
    runner.load_drafts()
    runner.step(False)                                                          # fake Gmail only
    import email
    import email.policy
    msg = email.message_from_bytes(backend.sent[0]["raw"], policy=email.policy.default)
    assert msg["Subject"] == "Bewerbung um einen Ausbildungsplatz zum Elektroniker für Betriebstechnik (m/w/d)"
    text = next(part.get_content() for part in msg.walk() if part.get_content_type() == "text/plain")
    assert "Ausbildungsplatz zum Elektroniker für Betriebstechnik (m/w/d) bei Elektro A bewerben." in text
    assert runner.items[0].path.name == "Amine_Haouam_Ausbildung_Elektroniker_Elektro_A.pdf"
