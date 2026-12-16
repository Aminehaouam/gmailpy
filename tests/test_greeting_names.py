"""Greeting, company names, one application per organisation, website
check and bounces (fake website / fake Gmail - nothing leaves the PC)."""
from __future__ import annotations

import base64
import email
import email.policy

import pytest

from firmen import bei_firma, clean_company_name, greeting, parse_person, resolve_greeting
from pflege_csv import CsvRunner, contact_warnings, select_companies
from website import WebsiteResearch, read_site

# -- greeting ------------------------------------------------------------------------------------


@pytest.mark.parametrize("address, contact, expected", [
    ("max.mueller@firma.de", "", "Sehr geehrter Herr Mueller,"),
    ("petra.klein@firma.de", "", "Sehr geehrte Frau Klein,"),
    ("ottmar.schaefer@enrw.de", "Herr Ottmar Schäfer", "Sehr geehrter Herr Schäfer,"),   # spelling of the list
    ("l.fischer@sw.de", "", "Sehr geehrte Damen und Herren,"),                                   # only an initial
    ("l.fischer@sw.de", "Frau Laura Fischer (Ausbildung)", "Sehr geehrte Frau Fischer,"),
    ("jelena.petrovic@firma.de", "", "Sehr geehrte Damen und Herren,"),                     # gender unclear
    ("info@firma.de", "Herr Dipl.-Ing. Max Müller", "Sehr geehrter Herr Müller,"),      # title is no name
    ("info@firma.de", "Herr Dipl.", "Sehr geehrte Damen und Herren,"),                  # past bug "Herr Dipl,"
    ("info@firma.de", "Frau Prof. Dr.-Ing. Anna Weber M.Sc.", "Sehr geehrte Frau Weber,"),
    ("bewerbung@firma.de", "", "Sehr geehrte Damen und Herren,"),
    ("sabine.lindner@we.de", "Herr Tom Bauer (Ausbildung)", "Sehr geehrte Frau Lindner,"),  # the address wins
    ("info.karlsruhe@firma.de", "", "Sehr geehrte Damen und Herren,"),
    ("azubi.elektro@firma.de", "", "Sehr geehrte Damen und Herren,"),
    ("66-ausbildung@stuttgart.de", "", "Sehr geehrte Damen und Herren,"),
    ("kasper@firma.de", "Frau Kasper (Ausbildungsleitung)", "Sehr geehrte Frau Kasper,"),  # nachname@
])
def test_greeting_rules(address, contact, expected):
    assert greeting(resolve_greeting(address, contact))[0] == expected


def test_website_people_give_gender_and_contact():
    from firmen import Person
    site_people = [Person("Jan", "Wiest", "m"), Person("Lena", "Kasper", "f")]
    assert greeting(resolve_greeting("j.wiest@firma.de", "", site_people))[0] == "Sehr geehrter Herr Wiest,"
    assert greeting(resolve_greeting("kasper@firma.de", "", site_people))[0] == "Sehr geehrte Frau Kasper,"
    assert greeting(resolve_greeting("jwiest@firma.de", "", site_people))[0] == "Sehr geehrter Herr Wiest,"
    hr = Person("Anna", "Berg", "f")
    assert greeting(resolve_greeting("info@firma.de", "", site_people, hr))[0] == "Sehr geehrte Frau Berg,"
    # website contact is someone else than the person of the address: the address wins
    assert greeting(resolve_greeting("max.mueller@firma.de", "", site_people, hr))[0] == \
        "Sehr geehrter Herr Mueller,"


def test_titles_never_become_a_name():
    for text in ("Herr Dipl.", "Herr Dr.", "Frau Prof.", "Herr Ing.", "Frau M.Sc.", "Herr B.Eng."):
        assert parse_person(text) is None, text
    assert parse_person("Dipl.-Ing. Max Müller").last == "Müller"


# -- company names ------------------------------------------------------------------------------

@pytest.mark.parametrize("raw, name", [
    ("StAnna", "St. Anna"), ("AWOKulmbach", "AWO Kulmbach"), ("StMariaDonaustauf", "St. Maria Donaustauf"),
    ("Seniorenzentrum StAnna", "Seniorenzentrum St. Anna"), ("BIRCO GmbH", "BIRCO GmbH"),
    ("SolarEdge GmbH", "SolarEdge GmbH"), ("Elektro Schmitt", "Elektro Schmitt"),
])
def test_company_names_are_cleaned(raw, name):
    assert clean_company_name(raw).name == name


@pytest.mark.parametrize("raw", ["Werre", "Salinen", "Bayreuth", "Hemer", "DiakonieNNO", "MALCHARtZECK",
                                 "Küenle Antriebssyst.GmbH&Co.KG", "Elektro Reibsch;feld-frei"])
def test_odd_names_are_looked_up(raw):
    assert clean_company_name(raw).unclear


@pytest.mark.parametrize("name, text", [
    ("Seniorenzentrum St. Anna", "beim Seniorenzentrum St. Anna"), ("AWO Kulmbach", "bei der AWO Kulmbach"),
    ("Gemeinde Oppenweiler", "bei der Gemeinde Oppenweiler"),
    ("Universität Heidelberg", "an der Universität Heidelberg"),
    ("Stadtwerke Konstanz", "bei den Stadtwerken Konstanz"), ("Müller Elektro GmbH", "bei der Müller Elektro GmbH"),
    ("Elektro Schmitt", "bei Elektro Schmitt"), ("Evangelisches Krankenhaus Bethel", "beim Evangelischen Krankenhaus Bethel"),
    ("Diakoneo", "bei Diakoneo"), ("Pflegedienst Sonne", "beim Pflegedienst Sonne"),
])
def test_article(name, text):
    assert bei_firma(name) == text


def test_bei_firma_in_letter_texts():
    from bereiche import fill
    values = {"firma": "AWO Kulmbach", "bei_firma": "bei der AWO Kulmbach"}
    assert fill("Ich möchte bei {firma} lernen. Bei {firma} ...", values) == \
        "Ich möchte bei der AWO Kulmbach lernen. Bei der AWO Kulmbach ..."


# -- duplicates, contacts, non-trainers --------------------------------------------------------

def _row(name, mail, **kw):
    row = {"name": name, "type": "Pflegeheim", "address": "Hauptstr. 1, 70173 Stuttgart", "email": mail}
    row.update(kw)
    return row


def test_one_application_per_organisation_by_domain_and_name():
    rows = [_row("Diakoneo", "recruiting@diakoneo.de"), _row("Diakoneo Ausbildung", "ausbildung@diakoneo.de"),
            _row("Haus Sonne GmbH", "info@haus-sonne.de"), _row("HAUS SONNE", "bewerbung@sonne-heim.com")]
    chosen, skipped = select_companies(rows)
    assert len(chosen) == 2                                         # Diakoneo once, Haus Sonne once


def test_same_contact_at_two_companies_is_reported():
    rows = [_row("Heim A", "info@a.de", contact="Frau Jahnke (Ausbildung)"),
            _row("Heim B", "info@b.de", contact="Frau Jahnke (Personal)")]
    chosen, _ = select_companies(rows)
    assert contact_warnings(chosen) == ["Gleicher Kontakt 'Jahnke' bei 2 Firmen: Heim A, Heim B"]


def test_companies_that_do_not_train_are_skipped_with_reason():
    rows = [_row("Heim A", "info@a.de", notes="Wir bilden derzeit nicht aus."), _row("Heim B", "info@b.de")]
    chosen, skipped = select_companies(rows)
    assert [c.name for c in chosen] == ["Heim B"] and skipped["bildet nicht aus"] == ["Heim A"]


# -- website --------------------------------------------------------------------------------------

PAGES = {
    "https://www.klinikum-bt.de/": """<html><head><title>Startseite | Klinikum Bayreuth</title></head><body>
        <a href="/impressum">Impressum</a> <a href="/karriere/ausbildung">Ausbildung</a></body></html>""",
    "https://www.klinikum-bt.de/impressum": """<html><body><p>Angaben gemäß § 5 TMG</p>
        <p>Klinikum Bayreuth GmbH</p><p>Preuschwitzer Str. 101, 95445 Bayreuth</p>
        <p>Geschäftsführer: Herr Dr. Hans Groß</p></body></html>""",
    "https://www.klinikum-bt.de/karriere/ausbildung": """<html><body><h2>Ausbildung bei uns</h2>
        <p>"Hier lernt man viel."<br>Mirko Lechner<br>Auszubildender im 2. Lehrjahr</p>
        <p>Ihre Ansprechpartnerin</p><p>Frau Dipl.-Päd. Sandra Vogel</p><p>Leitung Ausbildung</p>
        <p>Jan Wiest, Pflegedirektion</p></body></html>""",
}


def _fake_fetch(url):
    if url not in PAGES:
        raise OSError("not found")
    return url, PAGES[url]


def test_website_gives_real_name_and_ausbildung_contact():
    info = read_site("https://www.klinikum-bt.de", "bewerbung@klinikum-bt.de", "Bayreuth", fetch=_fake_fetch)
    assert info.ok and info.names[0] in ("Klinikum Bayreuth GmbH", "Klinikum Bayreuth")
    assert info.contact == {"first": "Sandra", "last": "Vogel", "gender": "f", "initial": ""}   # not the trainee
    assert any(p["last"] == "Wiest" and p["gender"] == "m" for p in info.people)


def test_website_cache(tmp_path):
    calls = []

    def fetch(url):
        calls.append(url)
        return _fake_fetch(url)
    research = WebsiteResearch(tmp_path / "cache.json", fetch=fetch, enabled=True)
    research.lookup("https://www.klinikum-bt.de", "", "Bayreuth")
    research.lookup("https://www.klinikum-bt.de", "", "Bayreuth")
    assert len(calls) == 3                                          # read once: start page + 2 pages
    again = WebsiteResearch(tmp_path / "cache.json", fetch=fetch, enabled=True)
    assert again.lookup("https://www.klinikum-bt.de", "", "Bayreuth").contact["last"] == "Vogel"
    assert len(calls) == 3


# -- in the run -----------------------------------------------------------------------------------

@pytest.fixture
def pflege(tmp_path):
    import test_pflege_csv as t
    from bereiche import BereichStore
    store = BereichStore(tmp_path / "data")
    bereich = store.get("pflege")
    bereich.file("basis").write_bytes(t._pdf(5))
    bereich.file("unterschrift").write_bytes(t._png())
    return bereich


def _runner(gmail, db, config, tmp_path, pflege, lines, research=None):
    import test_pflege_csv as t
    csv_file = tmp_path / "liste.csv"
    csv_file.write_text(t.HEADER + "\n" + "\n".join(lines) + "\n", encoding="utf-8-sig")
    config.data["bulk_delay_seconds"] = 0
    runner = CsvRunner(gmail, db, config.data, csv_file, pflege, research=research)
    runner.scan(tmp_path / "Bewerbungen")
    runner.load_drafts()
    return runner


class FakeResearch:
    def __init__(self, info):
        self.info = info

    def lookup(self, website, email_, raw_name=""):
        return self.info


def test_unclear_name_is_taken_from_the_website(gmail, db, config, backend, tmp_path, pflege):
    from website import SiteInfo
    info = SiteInfo(domain="klinikum-bt.de", ok=True, names=["Klinikum Bayreuth"],
                    contact={"first": "Sandra", "last": "Vogel", "gender": "f", "initial": ""})
    runner = _runner(gmail, db, config, tmp_path, pflege,
                     ["Bayreuth;Krankenhaus;Ring 2, 95445 Bayreuth;https://www.klinikum-bt.de;bewerbung@klinikum-bt.de;;yes;"
                      ";;;5;;"], FakeResearch(info))
    runner.step(False)
    msg = email.message_from_bytes(backend.sent[0]["raw"], policy=email.policy.default)
    text = next(p.get_content() for p in msg.walk() if p.get_content_type() == "text/plain").replace("\r\n", "\n")
    assert text.startswith("Sehr geehrte Frau Vogel,\n\nanbei sende ich Ihnen meine Bewerbung um einen "
                           "Ausbildungsplatz als Pflegefachmann ab 2027.")
    pdf = next(p for p in msg.walk() if p.get_content_type() == "application/pdf")
    assert pdf.get_filename() == "Amine_Haouam_Ausbildung_Pflegefachmann_Klinikum_Bayreuth.pdf"


def test_unclear_name_without_website_is_skipped(gmail, db, config, backend, tmp_path, pflege):
    runner = _runner(gmail, db, config, tmp_path, pflege,
                     ["Werre;Pflegeheim;Ring 2, 32049 Herford;;info@werre-heim.de;;yes;;;;5;;"])
    runner.step(False)
    assert backend.sent == [] and "Firmenname unklar" in runner.items[0].detail


def test_website_says_no_training(gmail, db, config, backend, tmp_path, pflege):
    from website import SiteInfo
    info = SiteInfo(domain="a.de", ok=True, no_training="Wir bilden derzeit nicht aus.")
    runner = _runner(gmail, db, config, tmp_path, pflege,
                     ["Pflegeheim A;Pflegeheim;Ring 2, 70173 Stuttgart;https://a.de;info@a.de;;yes;;;;5;;"],
                     FakeResearch(info))
    runner.step(False)
    assert backend.sent == [] and "bildet nicht aus" in runner.items[0].detail


def test_bounced_address_is_never_used_again(gmail, db, config, backend, tmp_path, pflege):
    db.add_bounce("info@a.de", "Adresse nicht gefunden")
    backend.earlier_sent.append("info@a.de")              # the e-mail that came back
    runner = _runner(gmail, db, config, tmp_path, pflege,
                     ["Pflegeheim A;Pflegeheim;Ring 2, 70173 Stuttgart;;info@a.de;;yes;;;;5;bewerbung@a.de;"])
    runner.step(False)
    assert len(backend.sent) == 1 and b"To: bewerbung@a.de" in backend.sent[0]["raw"]


def test_find_bounces(gmail, backend):
    body = base64.urlsafe_b64encode(b"Reporting-MTA: dns; googlemail.com\nFinal-Recipient: rfc822; "
                                    b"pdl@pius-stift.de\nAction: failed\nStatus: 5.1.1").decode()
    backend.bounce_messages = [
        {"id": "b1", "snippet": "Address not found Your message wasn&#39;t delivered to personal@schumm-pflege.de "
                                "because the address couldn&#39;t be found",
         "payload": {"headers": [{"name": "X-Failed-Recipients", "value": "personal@schumm-pflege.de"}]}},
        {"id": "b2", "snippet": "Delivery Status Notification (Failure)",
         "payload": {"headers": [], "parts": [{"mimeType": "message/delivery-status", "body": {"data": body}}]}},
        {"id": "b3", "snippet": "Delivery incomplete There was a temporary problem delivering your message to "
                                "ausbildung@r-stahl.de. Gmail will retry for 46 more hours.",
         "payload": {"headers": [{"name": "Subject", "value": "Delivery Status Notification (Delay)"}]}},
        {"id": "b4", "snippet": "Message blocked Your message to info@cd-pga.de has been blocked.",
         "payload": {"headers": []}},
        {"id": "b5", "snippet": "Recipient inbox full Your message couldn&#39;t be delivered to "
                                "elektro@wollenschlager.de. Their inbox is full",
         "payload": {"headers": []}},
    ]
    found = {b["address"]: b["reason"] for b in gmail.find_bounces()}
    assert found == {"personal@schumm-pflege.de": "Adresse nicht gefunden", "pdl@pius-stift.de": "nicht zustellbar",
                     "info@cd-pga.de": "vom Empfänger blockiert", "elektro@wollenschlager.de": "Postfach voll"}
    # a "Delay" notice is no bounce: Gmail still tries (ausbildung@r-stahl.de is fine)
    assert backend.sent == [] and backend.created == []
