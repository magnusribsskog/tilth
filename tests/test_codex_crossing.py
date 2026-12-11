"""The Codex adapter of a crossing (loam/codex_crossing.py): delivery always closes the
server and times its steps as before, the path Codex returns is preferred to a search, a
missing session file is refused, and the audit's header decoding reads only the wire form.
Whole crossings through it are in test_crossing.py (Fire)."""
import sys
import tempfile
import unittest
from pathlib import Path

SRC = str(Path(__file__).resolve().parent.parent / "src")
if SRC not in sys.path:                    # as run.py does; this file may be collected first
    sys.path.insert(0, SRC)

import suite_config  # noqa: F401  (before tilth: the suite never reads this machine's config)
from tilth.loam import crossing
from tilth.loam.codex_crossing import CodexCrossing

ITEMS = [{"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "=== loam === nonce n1 · x"}]},
         {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hello"}]}]


class Laps:
    def __init__(self):
        self.names = []

    def lap(self, name):
        self.names.append(name)


class Server:
    """A fake app server. fail: the method that raises."""
    def __init__(self, path=None, fail=None):
        self.calls, self.closed, self.path, self.fail = [], False, path, fail

    def __call__(self):                    # used as the factory: hands itself out
        return self

    def call(self, method, params, timeout=60):
        self.calls.append((method, params, timeout))
        if method == self.fail:
            raise RuntimeError(f"{method} failed")
        if method == "thread/start":
            return {"thread": {"id": "new-1", **({"path": self.path} if self.path else {})}}
        return {}

    def close(self):
        self.closed = True


class LR:
    """The parts of rotate the adapter reaches."""
    def __init__(self, home):
        self.CODEX_HOME = home
        self.planned, self.rendered = [], []

    def plan(self, rollout):
        self.planned.append(rollout)
        return {"report": {"fits": True}}

    def window(self, p, body, nonce, rotated, arch, rollout):
        self.rendered.append((p, body, nonce, rotated, arch, rollout))
        return ["rendered"]


class Deliver(unittest.TestCase):
    def test_start_then_inject_the_exact_items_then_close(self):
        srv, tm = Server(path="/x/rollout-new-1.jsonl"), Laps()
        new, path = CodexCrossing.deliver(srv, ITEMS, "/work", tm)
        self.assertEqual((new, path), ("new-1", "/x/rollout-new-1.jsonl"))
        self.assertEqual([c[0] for c in srv.calls], ["thread/start", "thread/inject_items"])
        self.assertEqual(srv.calls[0][1], {"cwd": "/work"})
        self.assertEqual(srv.calls[1][1], {"threadId": "new-1", "items": ITEMS})
        self.assertEqual(srv.calls[1][2], 120)
        self.assertTrue(srv.closed)
        self.assertEqual(tm.names, ["server_start", "thread_start", "inject", "server_close"])

    def test_the_server_is_closed_when_injection_fails(self):
        srv, tm = Server(fail="thread/inject_items"), Laps()
        with self.assertRaisesRegex(RuntimeError, "inject_items failed"):
            CodexCrossing.deliver(srv, ITEMS, "/work", tm)
        self.assertTrue(srv.closed)
        self.assertEqual(tm.names[-1], "server_close")

    def test_the_server_factory_is_called_once(self):
        made = []

        def factory():
            made.append(1)
            return Server()
        CodexCrossing.deliver(factory, ITEMS, "/work", Laps())
        self.assertEqual(len(made), 1)


class Rollout(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        (self.home / "sessions/2026").mkdir(parents=True)
        self.found = self.home / "sessions/2026/rollout-2026-12-11-new-1.jsonl"
        self.found.write_text("")
        self.host = CodexCrossing(LR(self.home))

    def tearDown(self):
        self.tmp.cleanup()

    def test_the_path_codex_returns_wins_over_a_search(self):
        self.assertEqual(self.host.rollout_of("new-1", "/given/by/codex.jsonl"), Path("/given/by/codex.jsonl"))

    def test_without_a_returned_path_the_file_is_found_on_disk(self):
        self.assertEqual(self.host.rollout_of("new-1", None), self.found)

    def test_no_returned_path_and_no_file_is_none(self):
        self.assertIsNone(self.host.rollout_of("other-9", None))

    def test_a_missing_rollout_is_refused_not_passed(self):
        self.assertEqual(CodexCrossing.verify(None, ITEMS, "n1"), "the new rollout is not on disk")

    def test_verify_is_crossings_read_back(self):
        seen = []
        real = crossing.read_back
        crossing.read_back = lambda r, items, nonce: seen.append((r, items, nonce)) or "item 2 differs"
        try:
            self.assertEqual(CodexCrossing.verify(self.found, ITEMS, "n1"), "item 2 differs")
        finally:
            crossing.read_back = real
        self.assertEqual(seen, [(self.found, ITEMS, "n1")])


class PlanRenderHeader(unittest.TestCase):
    def test_plan_and_render_go_to_the_module_given(self):
        lr = LR(Path("/codex"))
        host = CodexCrossing(lr)
        self.assertEqual(host.plan(Path("/r.jsonl")), {"report": {"fits": True}})
        self.assertEqual(host.render({"p": 1}, ["b"], "n1", "2026-12-11T00:00:00Z", "a.gz", Path("/r.jsonl")),
                         ["rendered"])
        self.assertEqual(lr.planned, [Path("/r.jsonl")])
        self.assertEqual(lr.rendered, [({"p": 1}, ["b"], "n1", "2026-12-11T00:00:00Z", "a.gz", Path("/r.jsonl"))])

    def test_header_text_is_the_first_developer_items_first_text(self):
        self.assertEqual(CodexCrossing.header_text(ITEMS), "=== loam === nonce n1 · x")

    def test_no_developer_opening_means_no_header(self):
        self.assertEqual(CodexCrossing.header_text(ITEMS[1:]), "")
        self.assertEqual(CodexCrossing.header_text([]), "")


if __name__ == "__main__":
    unittest.main()
