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
    assert run["sent"] == run["total"] == 3 and len(run["results"]) == 3    # 4 rows, 2 of them one organisation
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
    assert len(backend.sent) == 3 and len(backend.created) == 3 and len(web["sounds"]) == 3
    call("/api/start", {})                                       # the same list again: nobody gets a 2nd e-mail
    assert wait(lambda: call("/api/state")["run"]["state"] == "finished", timeout=30)
    assert len(backend.sent) == 3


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


def test_add_pages_to_the_base_pdf(web, tmp_path):
    import test_pflege_csv as t
    call, c = web["call"], web["c"]
    _ready_pflege(c)
    extra = tmp_path / "anabin.pdf"
    extra.write_bytes(t._pdf(2))
    web["dialogs"].answers = [str(extra)]
    result = call("/api/bereich/addpages", {"key": "pflege"})
    assert result["ok"] and "2 page(s)" in result["message"]
    assert any(s["value"] == "7 Seiten" for s in call("/api/bereich?key=pflege")["status"])
    assert call("/api/bereich/addpages", {"key": "pflege"}) == {"ok": False}            # cancelled: nothing
    assert call("/api/bereich/addpages", {"key": "gastronomie"})["status"] == 400        # no base PDF yet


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


# -- the app's own window (pywebview) -------------------------------------------------------

class FakeEvent(list):
    def __iadd__(self, fn):
        self.append(fn)
        return self


class FakeWebviewWindow:
    def __init__(self, url):
        self.url, self.destroyed = url, False
        self.events = type("E", (), {})()
        self.events.closed = FakeEvent()
        self.dialog_answers = []
        self.dialog_calls = []

    def destroy(self):
        self.destroyed = True
        for fn in self.events.closed:
            fn()

    def create_file_dialog(self, kind, **kwargs):
        self.dialog_calls.append((kind, kwargs))
        return self.dialog_answers.pop(0) if self.dialog_answers else None


class FakeWebview:
    class FileDialog:
        OPEN, SAVE = 10, 30

    def __init__(self, fail=False):
        self.fail, self.windows, self.start_kwargs = fail, [], None

    def create_window(self, title, url, **kwargs):
        self.windows.append(FakeWebviewWindow(url))
        return self.windows[-1]

    def start(self, func, **kwargs):
        if self.fail:
            raise RuntimeError("WebView2 runtime missing")
        import threading
        self.start_kwargs = kwargs
        thread = threading.Thread(target=func)
        thread.start()
        # the user clicks "Classic window" in the page
        import urllib.request
        url = self.windows[0].url
        base, token = url.split("/?t=")
        req = urllib.request.Request(base + "/api/classic", data=b"{}", headers={"X-Token": token})
        urllib.request.urlopen(req, timeout=5).read()
        thread.join(10)


def test_app_window_is_used_instead_of_a_browser(config, db, monkeypatch):
    import webapp
    fake = FakeWebview()
    monkeypatch.setattr(webapp, "load_webview", lambda: fake)
    monkeypatch.setattr(webapp, "open_window", lambda *a: pytest.fail("no browser window"))
    assert webapp.run_web(config, db, force_dry_run=True) == "classic"
    assert fake.windows[0].destroyed and fake.start_kwargs["private_mode"] is False
    assert not (config.paths.root / "window_profile").exists()


def test_browser_window_only_when_the_app_window_fails(config, db, monkeypatch):
    import webapp
    used = []
    monkeypatch.setattr(webapp, "load_webview", lambda: FakeWebview(fail=True))
    monkeypatch.setattr(webapp, "_browser_window", lambda url, c, state, profile: used.append(type(c.dialogs)))
    assert webapp.run_web(config, db, force_dry_run=True) == "closed"
    assert used == [webapp.Dialogs]


def test_quiet_browser_flags():
    import webapp
    for flag in ("--disable-extensions", "--disable-component-update", "--disable-sync", "--no-first-run"):
        assert flag in webapp.QUIET_BROWSER_FLAGS


def test_app_window_file_dialogs(monkeypatch):
    import sys
    import types
    import webapp
    monkeypatch.setitem(sys.modules, "webview", types.SimpleNamespace(FileDialog=FakeWebview.FileDialog))
    window = FakeWebviewWindow("x")
    dialogs = webapp.WebviewDialogs(window)
    window.dialog_answers = [("C:\\liste.csv",), "C:\\report.csv", None]
    assert dialogs.open_file("t", [("CSV", "*.csv"), ("Images", "*.png *.jpg")]) == "C:\\liste.csv"
    assert window.dialog_calls[0] == (10, {"directory": "", "file_types": ("CSV (*.csv)", "Images (*.png;*.jpg)")})
    assert dialogs.save_file("t", "report.csv", [("CSV", "*.csv")]) == "C:\\report.csv"
    assert window.dialog_calls[1][0] == 30 and window.dialog_calls[1][1]["save_filename"] == "report.csv"
    assert dialogs.open_file("t", [("CSV", "*.csv")]) == ""


# -- update ------------------------------------------------------------------------------------

class FakeUpdater:
    def __init__(self, latest="9.0.0", can=True):
        self.latest, self.can, self.started, self.checks = latest, can, 0, 0

    def check(self):
        self.checks += 1
        return {"current": "1.0", "latest": self.latest, "available": True, "can": self.can,
                "why": "" if self.can else "exe", "offline": False}

    def start_update(self):
        if not self.can:
            raise RuntimeError("exe")
        self.started += 1


def test_update_check_and_start(web):
    call, c = web["call"], web["c"]
    c.updater = FakeUpdater()
    assert call("/api/update")["latest"] == "9.0.0"
    call("/api/update")
    assert c.updater.checks == 1                        # not again right away
    call("/api/update?force=1")
    assert c.updater.checks == 2                        # "Check again" asks now
    c._update_checked -= 601
    call("/api/update")
    assert c.updater.checks == 3                        # and again after 10 minutes (app left open)
    assert call("/api/update", {})["ok"] and c.updater.started == 1


def test_no_update_while_a_run_is_active(web, tmp_path):
    call, c = web["call"], web["c"]
    c.updater = FakeUpdater()
    _ready_pflege(c)
    call("/api/gmail/connect", {})
    assert wait(lambda: c.gmail is not None)
    c.set_list(str(_list(tmp_path)))
    call("/api/options", {"delay": 30})
    call("/api/start", {})
    assert wait(lambda: call("/api/state")["run"]["handled"] == 1)
    assert call("/api/update", {})["error"] == "Stop the run first."
    call("/api/stop", {})
    assert c.updater.started == 0


def test_updater_versions(monkeypatch):
    import updater
    assert updater.parse_version("1.15.0") > updater.parse_version("1.14.10") > updater.parse_version("1.14.9")
    monkeypatch.setattr(updater, "latest_version", lambda timeout=8.0: "99.0.0")
    info = updater.check()
    assert info["available"] and info["latest"] == "99.0.0"
    monkeypatch.setattr(updater, "latest_version", lambda timeout=8.0: None)
    assert updater.check()["offline"] and not updater.check()["available"]


def test_review_shows_the_company_sentences(web, tmp_path):
    import test_pflege_csv as t
    call, c = web["call"], web["c"]
    _ready_pflege(c)
    path = tmp_path / "pflege_satz.csv"
    rows = [t._satz_row(), t._satz_row(name="Haus B", email="info@haus-b.de", website="", sicherheit="niedrig")]
    path.write_text(";".join(rows[0]) + "\n" + "\n".join(";".join(r.values()) for r in rows) + "\n",
                    encoding="utf-8-sig")
    c.set_list(str(path))
    review = call("/api/review")
    assert review["needed"] is False and review["sentences"] is True
    by_name = {r["name"]: r["satz"] for r in review["companies"]}
    anna = by_name["Seniorenzentrum St. Anna"]
    assert (anna["used"], anna["text"], anna["kurz"], anna["sicherheit"]) == ("ja", t.SATZ, t.KURZ, "hoch")
    assert anna["quelle"].startswith("https://st-anna.de") and anna["fakt"] and anna["im_satz"]
    assert by_name["Haus B"]["used"] == "nein" and by_name["Haus B"]["why"] == "Firmensatz unsicher, nicht verwendet"
