"""A cold-sitting question carries a `probe`: a differing answer is not let go, and nothing is scored (C30)."""
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def ui(ui):
    real = yaml.safe_load((ROOT / "content" / "ui.yaml").read_text(encoding="utf-8"))
    ui.update({k: v for k, v in real.items() if k.startswith("cold_")})
    return ui


@pytest.fixture
def engine(make_engine):
    return make_engine([{"kind": "cold-check", "text": "Cold.", "probe": "Which table?",
                         "model": "SELECT courier_id FROM couriers ORDER BY courier_id", "ordered": True,
                         "after_run": "Done."},
                        {"text": "Next."}])


def said(items):
    return [i["text"] for i in items if i["type"] == "teacher"]


def test_a_matching_answer_is_said_to_be_right(engine, ui):
    st, _, events = engine.answer(engine.start()[0], "SELECT courier_id FROM couriers ORDER BY courier_id")
    assert events[0]["outcome"] == "correct" and engine.pending(st) == {"mode": "continue"}
    assert said(engine.answer(engine.start()[0], "SELECT courier_id FROM couriers ORDER BY courier_id")[1]) == [ui["cold_yes"], "Done."]


def test_a_differing_answer_is_cityd_then_probed_then_shown(engine, ui):
    st, items, events = engine.answer(engine.start()[0], "SELECT courier_id FROM couriers LIMIT 3")
    assert events[0]["outcome"] == "miss"
    assert said(items) == [ui["cold_rows"].format(yours="3", want="200")]
    assert not [i for i in items if i.get("label")]  # the model stays hidden
    assert engine.pending(st) == {"mode": "answer", "step": 1, "variant": "main",
                                  "last": "SELECT courier_id FROM couriers LIMIT 3", "show": True}
    st, items, _ = engine.answer(st, "SELECT courier_id FROM couriers LIMIT 3")
    assert said(items) == ["Which table?"]
    st, items, events = engine.answer(st, "SELECT courier_id FROM couriers LIMIT 3")
    assert [i["label"] for i in items if i.get("label")] == ["Yours", "Model"]
    assert events[0]["outcome"] == "shown" and engine.pending(st) == {"mode": "continue"}


@pytest.mark.parametrize("sql, key", [
    ("SELECT nope FROM couriers", "cold_error"),
    ("SELECT courier_id, city FROM couriers", "cold_columns"),
    ("SELECT courier_id FROM couriers ORDER BY courier_id DESC", "cold_order"),
    ("SELECT city FROM couriers", "cold_values"),
])
def test_the_kind_of_difference_is_cityd(engine, ui, sql, key):
    _, items, _ = engine.answer(engine.start()[0], sql)
    assert said(items)[0].split(" ")[:3] == ui[key].split(" ")[:3]


def test_show_me_ends_the_question_with_both_results(engine):
    st = engine.start()[0]
    with pytest.raises(ValueError):
        engine.show(st)
    st, _, _ = engine.answer(st, "SELECT courier_id FROM couriers LIMIT 3")
    st, items, events = engine.show(st)
    assert [i["label"] for i in items if i.get("label")] == ["Yours", "Model"]
    assert said(items) == ["Done."] and events[0]["outcome"] == "shown"
    assert engine.pending(st) == {"mode": "continue"}


def test_every_cold_sitting_question_has_a_probe():
    for f in ["cold/lesson-01.yaml", "cold/lesson-02.yaml", "mongo/lesson-07.yaml"]:
        steps = yaml.safe_load((ROOT / "content" / f).read_text(encoding="utf-8"))["steps"]
        assert all(s.get("probe") for s in steps if s.get("kind") == "cold-check"), f
