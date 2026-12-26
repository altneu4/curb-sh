"""
Config-portal tests that need no database: the DB connection is swapped for
a fake that records the SQL it's given. What the restricted circuit_portal
role is actually allowed to do is checked against a real Postgres in the
end-to-end stack test (scripts/ci_smoke.py), not here.
"""

import pytest

import app as portal

ROWS = [
    ("SN1", 0, 0, False, "Water Heater", 30.0, True),
    ("SN1", 0, 1, True, None, None, False),
]
COLS = ["serial_number", "group_idx", "circuit_idx", "invert_display", "label",
        "breaker_amps", "is_240v_single_clamp"]


class _Col:
    def __init__(self, name):
        self.name = name


class FakeCursor:
    def __init__(self, log):
        self.log = log
        self.description = [_Col(c) for c in COLS]

    def execute(self, sql, params=None):
        self.log.append((sql, params))

    def fetchall(self):
        return ROWS

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeConn:
    def __init__(self, log):
        self.log = log
        self.committed = False

    def cursor(self):
        return FakeCursor(self.log)

    def commit(self):
        self.committed = True

    def close(self):
        pass


@pytest.fixture
def client(monkeypatch):
    log = []
    conns = []

    def fake_get_conn():
        conn = FakeConn(log)
        conns.append(conn)
        return conn

    monkeypatch.setattr(portal, "get_conn", fake_get_conn)
    portal.app.config["TESTING"] = True
    with portal.app.test_client() as c:
        yield c, log, conns


def test_index_renders_one_form_per_row_with_correct_checkboxes(client):
    c, _, _ = client
    html = c.get("/").get_data(as_text=True)
    assert html.count('<form id="row-') == 2
    assert "Water Heater" in html
    checked = [line for line in html.splitlines() if "checkbox" in line and "checked" in line]
    # Row 1 has only 240V set, row 2 has only Inverted set.
    assert len(checked) == 2
    assert any("is_240v_single_clamp" in line and 'form="row-1"' in line for line in checked)
    assert any("invert_display" in line and 'form="row-2"' in line for line in checked)


def test_save_sets_all_four_fields_and_commits(client):
    c, log, conns = client
    r = c.post("/save", data={
        "serial_number": "SN1", "group_idx": "0", "circuit_idx": "1",
        "label": "  Dryer  ", "breaker_amps": "30", "is_240v_single_clamp": "on",
        # invert_display absent -> unchecked -> False
    })
    assert r.status_code == 302
    sql, params = log[-1]
    assert sql.startswith("UPDATE circuit_config")
    assert params == ("Dryer", 30.0, False, True, "SN1", 0, 1)
    assert conns[-1].committed


def test_save_blank_fields_clear_to_null(client):
    c, log, _ = client
    c.post("/save", data={
        "serial_number": "SN1", "group_idx": "0", "circuit_idx": "0",
        "label": "   ", "breaker_amps": "",
    })
    assert log[-1][1][:2] == (None, None)


@pytest.mark.parametrize("data", [
    {"group_idx": "0", "circuit_idx": "0"},                                      # no serial
    {"serial_number": "SN1", "group_idx": "x", "circuit_idx": "0"},              # bad int
    {"serial_number": "SN1", "group_idx": "0", "circuit_idx": "0", "breaker_amps": "abc"},
    {"serial_number": "SN1", "group_idx": "0", "circuit_idx": "0", "breaker_amps": "0"},
    {"serial_number": "SN1", "group_idx": "0", "circuit_idx": "0", "breaker_amps": "-15"},
])
def test_save_rejects_bad_input_without_touching_db(client, data):
    c, log, _ = client
    assert c.post("/save", data=data).status_code == 400
    assert log == []
