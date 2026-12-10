import sys
import warnings
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
warnings.filterwarnings("ignore", category=DeprecationWarning)

from fastapi.testclient import TestClient  # noqa: E402

from pass_app.config import Settings  # noqa: E402
from pass_app.web import create_app  # noqa: E402


@pytest.fixture
def make_client(tmp_path):
    def _make(**kw):
        kw.setdefault("scan_debounce_s", 0)   # tests scan the same slip back to back on purpose
        s = Settings(db_path=tmp_path / "t.db", out_dir=tmp_path / "out",
                     base_url="http://pass.test:8787", **kw)
        app = create_app(s)
        c = TestClient(app)
        c.core = app.state.core
        return c
    return _make


@pytest.fixture
def client(make_client):
    return make_client(start_workers=False)


class Helper:
    def __init__(self, c):
        self.c = c

    def project(self, title, tasks=None, card=True, **kw):
        r = self.c.post("/api/projects", json={"title": title, "tasks": tasks or [], **kw})
        assert r.status_code == 201, r.text
        p = r.json()
        if card:
            assert self.c.post(f"/api/projects/{p['id']}/print-card").status_code == 200
        return self.c.get(f"/api/projects/{p['id']}").json()

    def scan(self, code):
        r = self.c.post("/scan", json={"code": code})
        assert r.status_code == 200, r.text
        return r.json()

    def get(self, pid):
        return self.c.get(f"/api/projects/{pid}").json()

    def rate(self, rating, **kw):
        r = self.c.post("/api/focus/rate", json={"rating": rating, **kw})
        assert r.status_code == 200, r.text
        return r.json()

    def finish(self, slip_code, rating="yellow"):
        """The card scan started the timer; scan the slip (finished early), then rate it.
        If the timer wasn't running (another was), the first slip scan starts it."""
        a = self.scan(slip_code)["action"]
        if a == "timer_started":
            a = self.scan(slip_code)["action"]
        assert a == "timer_ended_early", a
        return self.rate(rating)


@pytest.fixture
def h(client):
    return Helper(client)
