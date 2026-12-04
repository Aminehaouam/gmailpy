"""Search profiles (Pflege, Elektroniker jobs) and the website contact check."""

import sys
import threading
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from ba_browser import RunEvents, RunSettings, run  # noqa: E402
from ba_parser import Job, SearchPage, build_search_url, is_pflegefach, profile  # noqa: E402
from contact_check import check_job, check_jobs, relevant_links, website_of  # noqa: E402


def test_profiles_build_the_right_search():
    assert "suchbereich=jobs" in build_search_url("Elektroniker/in", suchbereich="jobs")
    assert profile("pflege_ausbildung")[1:3] == ("ausbildung", "Pflegefachmann")
    assert is_pflegefach("Pflegefachmann/-frau (Ausbildung)") and is_pflegefach("Pflegefachfrau")
    assert not is_pflegefach("Pflegeassistent/in") and not is_pflegefach("Altenpflegehelfer/in")
    assert profile("unknown")[0] == "Ausbildung Elektroniker/in"


class Session:
    def __init__(self):
        self.calls = []

    def search_url(self, url, page_number, only_elektroniker=True, matcher=None):
        self.calls.append((url, matcher))
        jobs = [Job("P-1", "t", "Pflegefachmann/-frau (Ausbildung)", "", "Heim A")]
        return SearchPage(jobs=jobs, all_count=1, max_results=1, page=1, size=25, specialties={})

    def fetch_detail(self, job, **_kw):
        job.contact_status = "ok"
        return job


def test_pflege_run_ignores_elektroniker_specialties():
    session, saved = Session(), []
    summary = run(session, RunSettings(profile="pflege_ausbildung", specialties={"Betriebstechnik"}),
                  known=lambda r: False, save=saved.append, events=RunEvents())
    assert summary["opened"] == 1 and saved[0].refnr == "P-1"
    url, matcher = session.calls[0]
    assert "was=Pflegefachmann" in url and "suchbereich=ausbildung" in url and matcher is is_pflegefach


SITE = {
    "https://www.hotel-adler.de": '<a href="/impressum">Impressum</a> <a href="/karriere/">Ausbildung</a>'
                                  '<a href="https://facebook.com/x">FB</a>',
    "https://www.hotel-adler.de/impressum": "Hotel Adler GmbH, info@hotel-adler.de, Inhaber Max Adler",
    "https://www.hotel-adler.de/karriere/": "Bewerbungen an Frau Petra Schulz: bewerbung@hotel-adler.de",
}


def fake_fetch(url):
    return SITE.get(url)


def test_links_stay_on_the_site():
    assert relevant_links("https://www.hotel-adler.de", SITE["https://www.hotel-adler.de"]) == [
        "https://www.hotel-adler.de/impressum", "https://www.hotel-adler.de/karriere/"]


def test_ba_email_confirmed_and_person_found():
    job = Job("1", "t", "b", "", "Hotel Adler", homepage="https://www.hotel-adler.de",
              emails=["bewerbung@hotel-adler.de"], contact_person="Frau Petra Schulz")
    check_job(job, fake_fetch)
    assert job.check_status == "bestätigt" and job.recommended_email == "bewerbung@hotel-adler.de"
    assert "auf der Website gefunden" in job.check_note


def test_other_address_on_website_is_recommended():
    job = Job("2", "t", "b", "", "Hotel Adler", homepage="www.hotel-adler.de",
              emails=["adler.hotel@web.de"], contact_person="Herr Klaus Meier")
    check_job(job, fake_fetch)
    assert job.check_status == "abweichend" and job.recommended_email == "bewerbung@hotel-adler.de"
    assert "NICHT auf der Website" in job.check_note


def test_website_from_email_domain_and_missing_site():
    job = Job("3", "t", "b", "", "Hotel Adler", emails=["info@hotel-adler.de"])
    assert website_of(job) == "https://hotel-adler.de"
    assert website_of(Job("4", "t", "b", "", "X", emails=["x@gmx.de"])) == ""
    lonely = check_job(Job("4", "t", "b", "", "X", emails=["x@gmx.de"]), fake_fetch)
    assert lonely.check_status == "keine Website" and lonely.recommended_email == "x@gmx.de"
    down = check_job(Job("5", "t", "b", "", "Y", homepage="https://down.example"), fake_fetch)
    assert down.check_status == "Website nicht erreichbar"


def test_check_many_in_parallel():
    jobs = [Job(str(i), "t", "b", "", "Hotel Adler", homepage="https://www.hotel-adler.de") for i in range(5)]
    saved = []
    count = check_jobs(jobs, saved.append, progress=lambda *a: None, stop=threading.Event(), fetch_page=fake_fetch)
    assert count == 5 and all(j.check_status == "von Website" for j in saved)
