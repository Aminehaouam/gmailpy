"""The web window: HTTP API, run control and safety (fake Gmail)."""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request

import pytest

from fakes import FakeGmailService
from gmail_client import GmailClient


class FakeDialogs:
    def __init__(self):
        self.answers: list[str] = []
        self.asked: list[str] = []

    def open_file(self, title, types, initial=None):
        self.asked.append(title)
        return self.answers.pop(0) if self.answers else ""

    def save_file(self, title, initial_name, types):
        self.asked.append(title)
        return self.answers.pop(0) if self.answers else ""

    def close(self):
        pass


@pytest.fixture
def web(config, db, backend, tmp_path):
    import gc
    import webapp
    gc.collect()        # Tk objects of earlier GUI tests: free them here, on the main thread
    opened, sounds = [], []

    def factory(paths, token_store, **kwargs):
        return GmailClient(FakeGmailService(backend), account_email=backend.account, num_retries=0)

    config.watch_folder = tmp_path / "Bewerbungen"
    config.paths.client_secret_file.parent.mkdir(parents=True, exist_ok=True)
    config.paths.client_secret_file.write_text("{}", encoding="utf-8")   # the fake Gmail ignores it
    dialogs = FakeDialogs()
    controller = webapp.Controller(config, db, gmail_factory=factory, dialogs=dialogs,
                                   open_path=opened.append, sound=lambda: sounds.append(1))
    httpd, url, token = webapp.make_server(controller)
    base = url.split("/?")[0]

    def call(path, body=None, token_=token):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(base + path, data=data, headers={"X-Token": token_,
                                                                       "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as res:
                return json.loads(res.read())
        except urllib.error.HTTPError as exc:
            return {"status": exc.code, **json.loads(exc.read() or b"{}")}

    yield {"c": controller, "call": call, "url": url, "base": base, "dialogs": dialogs, "opened": opened,
           "sounds": sounds}
    httpd.shutdown()


def wait(cond, timeout=20.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.05)
    return False


def _ready_pflege(c):
    import test_pflege_csv as t
    pflege = c.bereiche.get("pflege")
    pflege.file("basis").write_bytes(t._pdf(5))
    pflege.file("unterschrift").write_bytes(t._png())


def _list(tmp_path, rows=4, name="pflege_liste.csv"):
    import test_pflege_csv as t
    f = tmp_path / name
    f.write_text(t.HEADER + "\n" + "\n".join(t.ROWS[:rows]) + "\n", encoding="utf-8-sig")
    return f


def test_page_and_api_need_the_token(web):
    page = urllib.request.urlopen(web["url"], timeout=5).read().decode()
    assert "Send applications" in page and "__TOKEN__" not in page
    with pytest.raises(urllib.error.HTTPError):
        urllib.request.urlopen(web["base"] + "/?t=wrong", timeout=5)
    assert web["call"]("/api/state", token_="wrong")["status"] == 403
    assert web["call"]("/api/start", {}, token_="")["status"] == 403
    font = urllib.request.urlopen(web["base"] + "/fonts/manrope-latin-wght-normal.woff2", timeout=5)
    assert font.headers["Content-Type"] == "font/woff2"


def test_steps_list_analysis_and_bereich_from_the_file_name(web, tmp_path):
    call, c = web["call"], web["c"]
    state = call("/api/state")
    assert state["next"] == "Connect Gmail." and state["dry_run"] is True
    call("/api/gmail/connect", {})
    assert wait(lambda: call("/api/state")["gmail"]["state"] == "connected")
    web["dialogs"].answers.append(str(_list(tmp_path)))
    call("/api/list/choose", {})
    assert wait(lambda: "applications" in call("/api/state")["analysis"])
    state = call("/api/state")
    assert state["bereich"] == "pflege" and state["list"]["name"] == "pflege_liste.csv"
    assert state["analysis"]["rows"] == 4 and state["analysis"]["applications"] >= 3
    assert state["problems"] == ["Set up 'Pflegefachmann' in Bereiche (missing: base PDF, signature)."]
    _ready_pflege(c)
    assert call("/api/state")["next"].startswith("Ready")
    # each Bereich keeps its own list
    elektro = _list(tmp_path, name="elektro-ausbildung_bw.csv")
    web["dialogs"].answers.append(str(elektro))
    call("/api/list/choose", {})
    assert call("/api/state")["bereich"] == "elektroniker"
    call("/api/bereich/select", {"key": "pflege"})
    assert call("/api/state")["list"]["name"] == "pflege_liste.csv"


def test_test_run_sends_nothing(web, backend, tmp_path):
    call, c = web["call"], web["c"]
    _ready_pflege(c)
    call("/api/gmail/connect", {})
    assert wait(lambda: c.gmail is not None)
    c.set_list(str(_list(tmp_path)))
    call("/api/options", {"delay": 0})
    assert call("/api/review")["needed"] is False
    call("/api/start", {})
    assert wait(lambda: call("/api/state")["run"]["state"] == "finished")
    run = call("/api/state")["run"]
    assert run["sent"] == run["total"] == 4 and len(run["results"]) == 4
    assert backend.sent == [] and backend.created == []
    assert all(r["state"] == "dry_run" for r in run["results"])


def test_really_sending_needs_the_switch_and_respects_the_options(web, backend, tmp_path):
    call, c = web["call"], web["c"]
    _ready_pflege(c)
    call("/api/gmail/connect", {})
    assert wait(lambda: c.gmail is not None)
    c.set_list(str(_list(tmp_path)))
    call("/api/options", {"delay": 0, "priorities": ["A", "B", "C", "D"]})
    call("/api/really", {"on": True})
    assert call("/api/state")["dry_run"] is False
    call("/api/start", {})
    assert wait(lambda: call("/api/state")["run"]["state"] == "finished", timeout=30)
    assert len(backend.sent) == 4 and len(backend.created) == 4 and len(web["sounds"]) == 4
    call("/api/start", {})                                       # the same list again: nobody gets a 2nd e-mail
    assert wait(lambda: call("/api/state")["run"]["state"] == "finished", timeout=30)
    assert len(backend.sent) == 4


def test_pause_and_stop(web, backend, tmp_path):
    call, c = web["call"], web["c"]
    _ready_pflege(c)
    call("/api/gmail/connect", {})
    assert wait(lambda: c.gmail is not None)
    c.set_list(str(_list(tmp_path)))
    call("/api/options", {"delay": 30})                           # long pause between e-mails
    call("/api/start", {})
    assert wait(lambda: call("/api/state")["run"]["handled"] == 1)
    call("/api/pause", {})
    assert call("/api/state")["run"]["state"] == "paused"
    call("/api/pause", {})
    assert call("/api/state")["run"]["state"] == "running"
    call("/api/stop", {})
    state = call("/api/state")
    assert state["run"]["state"] == "stopped" and state["running"] is False
    assert state["run"]["handled"] == 1 and backend.sent == []


def test_elektroniker_needs_the_specialty_check(web, tmp_path):
    call, c = web["call"], web["c"]
    import test_elektroniker as te
    te._new_app(tmp_path)                                         # Bewerbungs_App_neu.html + CV
    c.bereiche.auto_import([tmp_path])
    call("/api/gmail/connect", {})
    assert wait(lambda: c.gmail is not None)
    rows = tmp_path / "elektro-liste.csv"
    import test_pflege_csv as t
    rows.write_text(t.HEADER + "\nElektro A;Elektrobetrieb;Hauptstr. 1, 70173 Stuttgart;;info@elektro-a.de;;yes;"
                    "Ausbildung Elektroniker für Betriebstechnik;https://x;2027;5;;\n", encoding="utf-8-sig")
    c.set_list(str(rows))
    assert c.bereich().key == "elektroniker"
    review = call("/api/review")
    assert review["needed"] and review["companies"][0]["detected"] == "Betriebstechnik"
    assert call("/api/start", {})["error"] == "Check the specialties first."
    call("/api/options", {"delay": 0})
    call("/api/start", {"specialties": {"info@elektro-a.de": ""}})   # changed to the neutral letter
    assert wait(lambda: call("/api/state")["run"]["state"] == "finished", timeout=30)
    saved = json.loads((c.bereich().path / "fachrichtungen.json").read_text(encoding="utf-8"))
    assert saved == {"info@elektro-a.de": ""}


def test_bereiche_page_edits_and_saves(web):
    call = web["call"]
    detail = call("/api/bereich?key=gastronomie")
    assert detail["ready"] is False and detail["letter"] == ""
    call("/api/bereich/save", {"key": "gastronomie", "fields": {"titel": "Fachmann für Restaurants"},
                               "letter": "erster Absatz bei {firma}.\n\nzweiter  Absatz.", "anlagen": "- Lebenslauf\nZeugnisse"})
    detail = call("/api/bereich?key=gastronomie")
    assert detail["letter"] == "erster Absatz bei {firma}.\n\nzweiter Absatz."
    assert detail["anlagen"] == "Lebenslauf\nZeugnisse" and detail["fields"]["titel"] == "Fachmann für Restaurants"
    assert call("/api/bereich/preview", {"key": "gastronomie"})["status"] == 400   # not ready: no PDF
    new = call("/api/bereich/new", {"name": "Mechatroniker"})
    assert new["key"] == "mechatroniker" and any(b["key"] == "mechatroniker" for b in call("/api/state")["bereiche"])


def test_preview_builds_the_pdf(web):
    call, c = web["call"], web["c"]
    _ready_pflege(c)
    assert call("/api/bereich/preview", {"key": "pflege"})["ok"]
    assert web["opened"] and web["opened"][0].name == "Vorschau.pdf"


def test_history_lists_the_database(web, tmp_path, backend):
    call, c = web["call"], web["c"]
    _ready_pflege(c)
    call("/api/gmail/connect", {})
    assert wait(lambda: c.gmail is not None)
    c.set_list(str(_list(tmp_path, rows=2)))
    call("/api/options", {"delay": 0})
    call("/api/really", {"on": True})
    call("/api/start", {})
    assert wait(lambda: call("/api/state")["run"]["state"] == "finished", timeout=30)
    rows = call("/api/history")["rows"]
    assert len(rows) == 2 and all(r["sent"] for r in rows)


def test_locked_test_mode_cannot_be_switched_off(config, db):
    import webapp
    c = webapp.Controller(config, db, force_dry_run=True, dialogs=FakeDialogs(), open_path=lambda p: None)
    with pytest.raises(webapp.UserError):
        c.set_really(True)
    assert c.dry_run


def test_webapp_never_talks_to_gmail_directly():
    """All Gmail writes go through CsvRunner/AttachmentManager (see test_no_send)."""
    from pathlib import Path
    source = (Path(__file__).resolve().parent.parent / "webapp.py").read_text(encoding="utf-8")
    for forbidden in (".send(", "create_draft", "drafts()", "messages()", "update_draft"):
        assert forbidden not in source, forbidden
