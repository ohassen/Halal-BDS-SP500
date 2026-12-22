import bds_screen
from bds_screen import decide, needs_second_look, screen_companies


def test_decide_flags_at_threshold_or_on_second_look():
    assert decide(0.3, "") == "TARGETED"
    assert decide(0.29, "") == "NOT_TARGETED"
    assert decide(0.1, "TARGETED") == "TARGETED"
    assert decide(0.1, "UNKNOWN") == "NOT_TARGETED"


def test_second_look_band():
    assert needs_second_look(0.05)
    assert needs_second_look(0.29)
    assert not needs_second_look(0.04)
    assert not needs_second_look(0.3)


def _fake(monkeypatch, scores, deep="NOT_TARGETED", fail_times=None, cost=0.0):
    """Stub the network steps. fail_times maps symbol -> how many calls fail first."""
    monkeypatch.setattr(bds_screen, "_run_spent", 0.0)
    calls = {"deep": [], "evidence": []}
    fail_left = dict(fail_times or {})

    def evidence(client, name, sym):
        calls["evidence"].append(sym)
        if client.spent >= client.max_usd:
            raise bds_screen.BudgetExceeded("limit")
        client.spent += cost
        if fail_left.get(sym, 0) > 0:
            fail_left[sym] -= 1
            raise RuntimeError("search down")
        return "evidence"

    monkeypatch.setattr(bds_screen, "gather_evidence", evidence)
    monkeypatch.setattr(bds_screen, "jev_scores",
                        lambda c, n, s, e: {k: (scores[s] if k == "israel_rnd" else 0.0)
                                            for k in bds_screen.JEV_QUESTIONS})

    def deep_verdict(client, name, sym):
        calls["deep"].append(sym)
        return deep

    monkeypatch.setattr(bds_screen, "deep_verdict", deep_verdict)
    return calls


def test_screen_maps_verdicts_and_only_second_looks_the_band(monkeypatch):
    calls = _fake(monkeypatch, {"AAA": 0.9, "BBB": 0.1, "CCC": 0.01}, deep="TARGETED")
    verdicts, rows, completed = screen_companies({"AAA": "A", "BBB": "B", "CCC": "C"}, "k")
    assert verdicts == {"AAA": "NO", "BBB": "NO", "CCC": "YES"}
    assert calls["deep"] == ["BBB"]
    assert completed and len(rows) == 3


def test_failed_name_is_retried_once_in_the_same_run(monkeypatch):
    calls = _fake(monkeypatch, {"AAA": 0.9, "BBB": 0.9}, fail_times={"BBB": 1})
    verdicts, rows, completed = screen_companies({"AAA": "A", "BBB": "B"}, "k")
    assert verdicts == {"AAA": "NO", "BBB": "NO"}
    assert calls["evidence"] == ["AAA", "BBB", "BBB"]
    assert completed


def test_name_failing_twice_keeps_its_old_verdict_without_rerunning_the_quarter(monkeypatch):
    _fake(monkeypatch, {"AAA": 0.9, "BBB": 0.9}, fail_times={"BBB": 5})
    verdicts, rows, completed = screen_companies({"AAA": "A", "BBB": "B"}, "k")
    assert verdicts == {"AAA": "NO"}
    assert completed  # no full re-screen tomorrow
    assert rows[-1]["symbol"] == "BBB" and rows[-1]["final"] == "ERROR"


def test_budget_stop_leaves_the_rest_on_their_old_verdict(monkeypatch):
    _fake(monkeypatch, {"AAA": 0.01, "BBB": 0.01, "CCC": 0.01}, cost=1.0)
    verdicts, rows, completed = screen_companies({"AAA": "A", "BBB": "B", "CCC": "C"}, "k",
                                                 max_usd=2.0)
    assert verdicts == {"AAA": "YES", "BBB": "YES"}
    assert completed


def test_spend_cap_covers_every_call_in_the_run(monkeypatch):
    _fake(monkeypatch, {"AAA": 0.01, "BBB": 0.01, "CCC": 0.01}, cost=1.0)
    first, _, _ = screen_companies({"AAA": "A", "BBB": "B"}, "k", max_usd=2.0)
    second, _, _ = screen_companies({"CCC": "C"}, "k", max_usd=2.0)
    assert set(first) == {"AAA", "BBB"}
    assert second == {}


class _StubClient:
    def __init__(self, post_reply=None, chat_reply=None):
        self.post_reply, self.chat_reply = post_reply, chat_reply

    def post(self, path, body, timeout=180):
        return self.post_reply

    def search_chat(self, model, prompt, max_results, max_tokens):
        return self.chat_reply


def test_jev_scores_reads_noul_and_rejects_missing_answers():
    full = {"answers": {k: {"noul": 0.4} for k in bds_screen.JEV_QUESTIONS}}
    assert set(bds_screen.jev_scores(_StubClient(full), "A", "AAA", "e").values()) == {0.4}
    partial = {"answers": {"israel_rnd": {"noul": 0.9}}}
    try:
        bds_screen.jev_scores(_StubClient(partial), "A", "AAA", "e")
        raise AssertionError("expected ValueError")
    except ValueError:
        pass


def test_deep_verdict_takes_the_last_verdict_line():
    text = "VERDICT: NOT_TARGETED was my first thought.\nVERDICT: TARGETED\nCONFIDENCE: 0.7"
    assert bds_screen.deep_verdict(_StubClient(chat_reply={"content": text}), "A", "AAA") == "TARGETED"
    assert bds_screen.deep_verdict(_StubClient(chat_reply={"content": "no verdict"}), "A", "AAA") == "UNKNOWN"


def test_client_refuses_calls_past_the_budget():
    c = bds_screen._Client("k", max_usd=1.0)
    c.spent = 1.0
    try:
        c.post("/x", {})
        raise AssertionError("expected BudgetExceeded")
    except bds_screen.BudgetExceeded:
        pass
