import copy
from difflib import SequenceMatcher

from checker.mongoparse import normalise as mongo_normalise

from .sql import normalise, tokens


def _teacher(text, style=None):
    item = {"type": "teacher", "text": text}
    if style:
        item["style"] = style
    return item


class Engine:
    """The sitting as a state machine. It knows neither the web nor the progress file."""

    def __init__(self, steps, runner, ui, rng):
        self.steps, self.runner, self.ui, self.rng = steps, runner, ui, rng
        self._cache = {}

    # ---- public

    def start(self, skip=()):
        """Begin a sitting. `skip` lists steps to step over: an opening cold check that borrows from a lesson
        the learner has not met yet."""
        st = {"skip": list(skip), "pos": 0, "phase": "continue", "playing": {"step": 0, "variant": "main"},
              "misses": 0, "rung": 0, "why": None, "queue": [], "returned": [],
              "last_narration": None, "last_ui": {}}
        items = []
        self._enter(st, items)
        return st, self._tag(st, items), []

    def _tag(self, st, items):
        """Teacher text in a Python or MongoDB step says so, so the screen colours its inline code that way."""
        lang = self._lang(self.steps[st["playing"]["step"]]) if st["phase"] != "done" else "sql"
        if lang != "sql":
            for item in items:
                if item["type"] == "teacher":
                    item["lang"] = lang
        return items

    def pending(self, st):
        phase, step = st["phase"], st["playing"]["step"]
        if phase == "run":
            out = {"mode": "run", "sql": self.steps[step]["shows"][st.get("ran", 0)]}
        elif phase == "answer":
            out = {"mode": "answer", "step": step + 1, "variant": st["playing"]["variant"]}
            for key in ("start", "after"):  # the editor opens with the data typed, and the lines that use the answer
                if self._cur(st).get(key):
                    out[key] = self._cur(st)[key]
            if self._probed(st) and st["misses"]:  # the editor keeps what was typed, and the question can be ended
                out.update(last=st["last"], show=True)
        else:
            return {"mode": phase}
        if self._lang(self.steps[step]) != "sql":
            out["lang"] = self._lang(self.steps[step])
        return out

    def progress(self, st):
        """Where the learner is in this lesson: steps finished, and steps in all (skipped ones do not count)."""
        skip = st.get("skip", ())
        total = len(self.steps) - len(skip)
        if st["phase"] == "done":
            return {"done": total, "total": total}
        return {"done": st["pos"] - sum(1 for i in skip if i < st["pos"]), "total": total}

    def advance(self, state):
        st, items = copy.deepcopy(state), []
        cur = self.steps[st["playing"]["step"]]
        if st["phase"] == "run":
            ran = st.get("ran", 0)
            code = cur["shows"][ran]
            items += [self._learner(cur, code), self.runner.run(cur, code, check=False).item()]
            st["ran"] = ran + 1
            if st["ran"] == len(cur["shows"]):  # a step may show several sentences, one Run for each
                if cur.get("after_run"):
                    items.append(_teacher(cur["after_run"].strip()))
                st["phase"] = "continue"
        elif st["phase"] == "continue":
            if st["playing"]["variant"] == "main":
                st["pos"] = st["playing"]["step"] + 1
            self._enter(st, items)
        else:
            raise ValueError("nothing to continue")
        return st, self._tag(st, items), []

    def answer(self, state, text):
        st = copy.deepcopy(state)
        if st["phase"] != "answer":
            raise ValueError("not waiting for an answer")
        cur, step, variant = self._cur(st), st["playing"]["step"], st["playing"]["variant"]
        res = self.runner.run(cur, text)
        items = [self._learner(cur, text), self._outcome(cur, res)]
        before = st["misses"]

        def event(outcome):
            return {"step": step + 1, "variant": variant, "typed": text, "outcome": outcome, "misses": before}

        if self._probed(st):
            return self._follow_up(st, cur, text, res, items, event)
        if variant == "main" and self.steps[step].get("kind") == "cold-check":
            items = [self._learner(cur, text)]
            self._compare(st, cur, res, items)
            return st, self._tag(st, items), [event("shown")]
        if self._correct(cur, res):
            outcome = self._on_correct(st, cur, step, variant, text, items)
            return st, self._tag(st, items), [event(outcome)]
        self._on_miss(st, cur, text, res, items)
        return st, self._tag(st, items), [event("miss")]

    def show(self, state):
        """The learner ends a probed cold question: their last result beside the model's."""
        st = copy.deepcopy(state)
        if st["phase"] != "answer" or not (self._probed(st) and st["misses"]):
            raise ValueError("nothing to show")
        cur, items = self._cur(st), []
        event = {"step": st["playing"]["step"] + 1, "variant": "main", "typed": st["last"], "outcome": "shown",
                 "misses": st["misses"]}
        self._compare(st, cur, self.runner.run(cur, st["last"]), items)
        return st, self._tag(st, items), [event]

    # ---- cold questions

    def _probed(self, st):
        """A cold-sitting question: an answer that differs is not let go (C30)."""
        step = self.steps[st["playing"]["step"]]
        return st["playing"]["variant"] == "main" and step.get("kind") == "cold-check" and "probe" in step

    def _compare(self, st, cur, res, items):
        if cur.get("check"):  # a function prints nothing itself, so both are shown on the check's calls
            items.append(_teacher(f"Both were tried on these lines:\n\n```python\n{cur['check'].strip()}\n```"))
            items += [res.item("Yours", checked=True), self.runner.run(cur, cur["model"]).item("Model", checked=True)]
        else:
            items += [res.item("Yours"), self.runner.run(cur, cur["model"]).item("Model")]
        if cur.get("after_run"):
            items.append(_teacher(cur["after_run"].strip()))
        st["phase"] = "continue"

    def _follow_up(self, st, cur, text, res, items, event):
        if self._correct(cur, res):
            items.append(_teacher(self.ui["cold_yes"]))
            if cur.get("after_run"):
                items.append(_teacher(cur["after_run"].strip()))
            st["phase"] = "continue"
            return st, self._tag(st, items), [event("correct")]
        st["misses"] += 1
        st["last"] = text
        if st["misses"] >= 3:
            items = items[:1]
            self._compare(st, cur, res, items)
            return st, self._tag(st, items), [event("shown")]
        items.append(_teacher(self._gap(cur, res) if st["misses"] == 1 else cur["probe"]))
        return st, self._tag(st, items), [event("miss")]

    def _gap(self, cur, res):
        """In words, how this result parts from the model's, without showing the model's."""
        ui = self.ui
        if res.error:
            return ui["cold_error"]
        want, flags = self._run(cur, cur["model"]), self._flags(cur)
        if self._lang(cur) == "python":
            mine, theirs = (len(r.judged.output.strip().splitlines()) for r in (res, want))
            return ui["cold_lines"].format(yours=mine, want=theirs) if mine != theirs else ui["cold_printed"]
        if len(res.full) != len(want.full):
            return ui["cold_rows"].format(yours=f"{len(res.full):,}", want=f"{len(want.full):,}")
        if res.full and len(res.full[0]) != len(want.full[0]):
            return ui["cold_columns"].format(yours=len(res.full[0]), want=len(want.full[0]))
        loose = {**flags, "ordered": False}
        if flags["ordered"] and res.key(loose) == want.key(loose):
            return ui["cold_order"]
        return ui["cold_values"]

    def solves(self, st, code):
        """Would this code be taken as the answer to the step now waiting? Read-only. The guard on side
        questions uses it, so a reply that gives the answer away can be replaced."""
        if st["phase"] != "answer":
            return False
        cur = self._cur(st)
        return self._correct(cur, self.runner.run(cur, code))

    # ---- moving through the lesson

    def _enter(self, st, items):
        j = st["pos"]
        while j in st.get("skip", ()):
            j += 1
        st["pos"] = j
        if j >= len(self.steps):
            if st["queue"]:
                return self._begin_return(st, items, st["queue"].pop(0)["step"])
            st["phase"] = "done"
            return
        cold = self.steps[j].get("kind") == "cold-check"
        # the step before a closing cold check says "one more question", so every waiting return plays before it
        closing = j == len(self.steps) - 2 and self.steps[-1].get("kind") == "cold-check"
        due = [q for q in st["queue"] if q["due"] <= j or cold or closing]
        if due:
            st["queue"].remove(due[0])
            return self._begin_return(st, items, due[0]["step"])
        self._begin_step(st, items, j)

    def _begin_return(self, st, items, i):
        st["returned"].append(i)
        st.update(playing={"step": i, "variant": "return"}, misses=0, rung=0, why=None)
        items.append(_teacher(self.steps[i]["return"]["text"].strip()))
        st["phase"] = "answer"

    def _begin_step(self, st, items, j):
        s = self.steps[j]
        st.update(playing={"step": j, "variant": "main"}, misses=0, rung=0, why=None)
        style = s["kind"] if s.get("kind") in ("aside", "recap") else None
        items.append(_teacher(s["text"].strip(), style))
        if "model" in s:
            st["phase"] = "answer"
        elif s.get("shows"):
            st["phase"], st["ran"] = "run", 0
        else:
            st["phase"] = "continue"

    def _cur(self, st):
        s = self.steps[st["playing"]["step"]]
        if st["playing"]["variant"] != "return":
            return s
        # a return is played in its step's language and on its step's data
        return {**{k: s[k] for k in ("lang", "data") if k in s}, **s["return"]}

    @staticmethod
    def _lang(step):
        return step.get("lang", "sql")

    def _learner(self, cur, text):
        item = {"type": "learner", "sql": text}
        if self._lang(cur) != "sql":
            item["lang"] = self._lang(cur)
        return item

    @staticmethod
    def _outcome(cur, res):
        """What the learner sees of a run. A function prints nothing, so when the step has hidden check lines and the
        answer printed nothing, show the lines the answer was tried on and what it gave on them."""
        item = res.item()
        if cur.get("check") and hasattr(res, "judged") and not item["text"].strip() and not item["error"]:
            item = res.item(checked=True)
            item["tried"] = cur["check"].strip()
        return item

    def _norm(self, cur, text):
        """Text in a form that is equal when only trivial things differ."""
        lang = self._lang(cur)
        if lang == "mongo":
            return mongo_normalise(text)
        return " ".join(text.split()) if lang == "python" else normalise(text)

    # ---- judging an answer

    def _run(self, cur, code):
        """A model, accepted or wrong answer, run once and kept. None if it does not run."""
        key = (self._lang(cur), cur.get("data", ""), cur.get("check"), code)
        if key not in self._cache:
            r = self.runner.run(cur, code)
            self._cache[key] = None if r.error else r
        return self._cache[key]

    @staticmethod
    def _flags(cur):
        # a MongoDB document is judged by its values, so the order of its fields is always free
        return {"ordered": cur.get("ordered", False),
                "any_column_order": cur.get("any_column_order", False) or cur.get("lang") == "mongo"}

    def _correct(self, cur, res):
        if res.error:
            return False
        for sql in [cur["model"], *cur.get("accepts", [])]:
            want = self._run(cur, sql)
            if want is not None and res.key(self._flags(cur)) == want.key(self._flags(cur)):
                return True
        return False

    def _on_correct(self, st, cur, step, variant, text, items):
        if st["why"]:
            items.append(_teacher(st["why"][0].upper() + st["why"][1:]))
        self._narrate(st, cur, items)
        queued = {q["step"] for q in st["queue"]}
        if (variant == "main" and st["misses"] >= 1 and "return" in self.steps[step]
                and step not in st["returned"] and step not in queued):
            st["queue"].append({"step": step, "due": step + 3})
        st["phase"] = "continue"
        return "correct"

    def _narrate(self, st, cur, items):
        pool = list(cur.get("narration", []))
        if not pool:
            return
        line = self.rng.choice([x for x in pool if x != st["last_narration"]] or pool)
        st["last_narration"] = line
        if line.strip():
            items.append(_teacher(line))

    def _pick(self, st, key):
        options = self.ui[key]
        line = self.rng.choice([x for x in options if x != st["last_ui"].get(key)] or options)
        st["last_ui"][key] = line
        return line

    # ---- the correction ladder

    def _match_wrong(self, cur, text, res):
        mine = self._norm(cur, text)
        wrong = cur.get("wrong", [])
        for w in wrong:  # the very sentence first, so a look-alike result cannot steal it
            if self._norm(cur, w.get("sql") or w.get("code")) == mine:
                return w
        if res.error is None:
            for w in wrong:
                want = self._run(cur, w.get("sql") or w.get("code"))
                if want is not None and res.key(self._flags(cur)) == want.key(self._flags(cur)):
                    return w
        return None

    def _differs(self, cur, text):
        """The first piece where the learner's SQL and the model answer part. None in Python or if equal."""
        if self._lang(cur) != "sql":
            return None
        mine, usual = tokens(text), tokens(cur["model"])
        key = lambda ts: [t if t.startswith("'") else t.lower() for t in ts]
        for tag, i1, i2, j1, j2 in SequenceMatcher(None, key(mine), key(usual), autojunk=False).get_opcodes():
            if tag != "equal":
                return " ".join(mine[i1:i2]) or "(nothing)", " ".join(usual[j1:j2]) or "(nothing)"
        return None

    def _next_rung(self, st, cur, text, res):
        r = st["rung"]
        if r == 0:
            return 1
        if r == 1 and self._match_wrong(cur, text, res):
            return 2
        if r <= 2 and cur.get("walk"):
            return 3
        return 4

    def _on_miss(self, st, cur, text, res, items):
        st["misses"] += 1
        before = st["rung"]
        rung = st["rung"] = self._next_rung(st, cur, text, res)
        if rung == 1:
            items.append(_teacher(self._pick(st, "again")))
            if cur.get("thinking_order"):
                items.append(_teacher(cur["thinking_order"]))
        elif rung == 2:
            w = self._match_wrong(cur, text, res)
            items.append(_teacher(w.get("ask") or w["tell"]))
            st["why"] = w.get("why")
        elif rung == 3:
            steps = "\n".join(f"{i}. {w}" for i, w in enumerate(cur["walk"], 1))
            items.append(_teacher(f"{self._pick(st, 'walk_intro')}\n\n{steps}"))
        else:
            items.append(_teacher(f"{self._pick(st, 'show_answer')}\n\n```{self._lang(cur)}\n{cur['model']}\n```"))
            # the answer was already on the screen and the learner still missed: say which piece differs
            d = self._differs(cur, text) if before == 4 else None
            if d:
                items.append(_teacher(self._pick(st, "differs").format(yours=d[0], usual=d[1])))
