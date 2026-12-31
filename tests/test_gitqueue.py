"""GitOpQueue (ferrodac.ui.gitqueue): project git ops run off the GUI thread, one at a
time per repository, FIFO, with waiting commits merged into one. A fake TaskRunner
records run() calls and the tests complete them by hand; a fake repo factory records
what each commit would have written. Offscreen Qt (the queue re-drains on a QTimer)."""
import os
import time
import types

import pytest

pytest.importorskip("qtpy")

pytestmark = pytest.mark.ui

SHA = "a" * 40


class FakeRunner:
    """Records run() calls; the test completes them (on the test thread)."""

    def __init__(self):
        self.calls = []
        self.reject = 0                         # refuse this many run() calls

    def run(self, fn, *, title, why="", exclusive="", on_busy="supersede",
            on_done=None, on_error=None, **_kw):
        if self.reject:
            self.reject -= 1
            return None
        call = types.SimpleNamespace(fn=fn, title=title, exclusive=exclusive,
                                     on_busy=on_busy, on_done=on_done,
                                     on_error=on_error, ended=False)
        self.calls.append(call)
        return call

    def in_flight(self):
        return [c for c in self.calls if not c.ended]

    def complete(self, call):
        """Run the work (as the worker would) and deliver its result."""
        call.ended = True
        call.on_done(call.fn(None))

    def fail(self, call, msg):
        call.ended = True
        call.on_error(msg)


def _queue(did=None):
    from ferrodac.ui.gitqueue import GitOpQueue
    runner = FakeRunner()
    commits = []                                # (path, message, author)

    class FakeRepo:
        def __init__(self, path):
            self.path = path
            self.last_error, self.did = None, did

        def commit(self, message, author=None):
            commits.append((self.path, message, author))
            return SHA

    return runner, commits, GitOpQueue(runner, repo_factory=FakeRepo)


def _pump(qapp, cond, timeout=2.0):
    deadline = time.time() + timeout
    while time.time() < deadline and not cond():
        qapp.processEvents()
        time.sleep(0.005)
    qapp.processEvents()
    return cond()


def test_commits_serialize_and_coalesce(qapp, tmp_path):
    runner, commits, q = _queue()
    p = str(tmp_path)
    got = {"A": [], "B": [], "C": []}

    def cb(name):
        return lambda sha, err: got[name].append((sha, err))

    q.commit(p, "Recorded run_1", author=("Ada", "ada@x"), on_done=cb("A"))
    assert len(runner.calls) == 1                       # A started at once
    assert runner.calls[0].exclusive == f"git:{os.path.abspath(p)}"
    assert runner.calls[0].on_busy == "reject"
    q.commit(p, "Layout: L", author=("Ada", "ada@x"), on_done=cb("B"))
    q.commit(p, "Checkpoint", author=("Ada", "ada@x"), on_done=cb("C"))
    assert len(runner.in_flight()) == 1                 # B and C wait behind A
    assert q.busy(p)

    runner.complete(runner.calls[0])
    assert got["A"] == [(SHA, None)]
    assert _pump(qapp, lambda: len(runner.calls) == 2)  # ONE run for B and C
    assert len(runner.in_flight()) == 1
    runner.complete(runner.calls[1])
    assert [c[1] for c in commits] == ["Recorded run_1",
                                       "Layout: L (+1 more: Checkpoint)"]
    assert commits[1][2] == ("Ada", "ada@x")
    assert got["B"] == [(SHA, None)] and got["C"] == [(SHA, None)]
    _pump(qapp, lambda: False, timeout=0.3)             # nothing else starts
    assert len(runner.calls) == 2
    assert got == {"A": [(SHA, None)], "B": [(SHA, None)], "C": [(SHA, None)]}
    assert not q.busy(p) and not q.busy()


@pytest.mark.parametrize("did, heard", [
    ({"pulled": ["a.txt"]}, True), ({"behind": {"b.txt": {"kind": "held"}}}, True), ({}, False)])
def test_a_commit_that_finished_a_merge_says_so_first(qapp, tmp_path, did, heard):
    """The app hears of the files that changed before the commit's own callback runs, and only
    where there is something to hear."""
    from ferrodac.core.projectgit import SyncResult
    did = SyncResult(True, "", **did)
    runner, _commits, q = _queue(did)
    order, path = [], os.path.abspath(str(tmp_path))
    q.on_did = lambda *a: order.append(a)
    q.commit(path, "A", on_done=lambda sha, err: order.append(sha))
    runner.complete(runner.calls[0])
    assert order == [(path, did)] * heard + [SHA]


def test_coalesced_message_is_capped():
    from ferrodac.ui.gitqueue import MAX_MESSAGE, coalesce_messages
    assert coalesce_messages(["only"]) == "only"
    assert coalesce_messages(["a", "b", "c"]) == "a (+2 more: b; c)"
    long = coalesce_messages(["first"] + [f"edit {i}" for i in range(100)])
    assert len(long) == MAX_MESSAGE and long.startswith("first (+100 more: edit 0; ")


def test_error_does_not_stall_queue(qapp, tmp_path):
    runner, _commits, q = _queue()
    p = str(tmp_path)
    got_a, got_b = [], []
    q.commit(p, "A", on_done=lambda sha, err: got_a.append((sha, err)))
    q.run(p, lambda repo: ("pulled", repo.path), title="Syncing project",
          on_done=got_b.append, on_error=got_b.append)
    assert len(runner.calls) == 1
    runner.fail(runner.calls[0], "git exploded")
    assert got_a == [(None, "git exploded")]            # the commit's caller hears why
    assert _pump(qapp, lambda: len(runner.calls) == 2)  # …and B still runs
    runner.complete(runner.calls[1])
    assert got_b == [("pulled", os.path.abspath(p))]
    assert not q.busy(p)


def test_raising_callback_does_not_stall_queue(qapp, tmp_path):
    runner, _commits, q = _queue()
    p = str(tmp_path)

    def boom(_sha, _err):
        raise RuntimeError("callback bug")
    q.commit(p, "A", on_done=boom)
    q.run(p, lambda repo: "ok", title="op")
    runner.complete(runner.calls[0])
    assert _pump(qapp, lambda: len(runner.calls) == 2)


def test_different_repos_run_concurrently(qapp, tmp_path):
    runner, _commits, q = _queue()
    p1, p2 = str(tmp_path / "one"), str(tmp_path / "two")
    q.commit(p1, "A")
    q.commit(p2, "B")
    flying = runner.in_flight()
    assert len(flying) == 2
    assert {c.exclusive for c in flying} == {f"git:{os.path.abspath(p1)}",
                                             f"git:{os.path.abspath(p2)}"}


def test_ops_and_commits_keep_fifo_order(qapp, tmp_path):
    runner, commits, q = _queue()
    p = str(tmp_path)
    order = []
    q.commit(p, "before", on_done=lambda sha, err: order.append("before"))
    q.run(p, lambda repo: "pulled", title="Pulling", on_done=order.append)
    q.commit(p, "after", on_done=lambda sha, err: order.append("after"))
    for n in (1, 2, 3):
        assert _pump(qapp, lambda n=n: len(runner.calls) == n)
        assert len(runner.in_flight()) == 1
        runner.complete(runner.calls[-1])
    assert [c.title for c in runner.calls][1] == "Pulling"
    assert order == ["before", "pulled", "after"]
    assert [c[1] for c in commits] == ["before", "after"]   # never merged across the pull


def test_rejected_run_is_retried(qapp, tmp_path):
    """The runner still holds the repo's lane (run() → None): the op goes back to the
    front of the queue and starts on a retry, not lost and not reordered."""
    runner, commits, q = _queue()
    p = str(tmp_path)
    runner.reject = 1
    q.commit(p, "A")
    assert runner.calls == [] and q.busy(p)             # refused, still waiting
    assert _pump(qapp, lambda: len(runner.calls) == 1)
    runner.complete(runner.calls[0])
    assert [c[1] for c in commits] == ["A"]


def test_shutdown_drops_unstarted_ops(qapp, tmp_path):
    runner, commits, q = _queue()
    p = str(tmp_path)
    got = []
    q.commit(p, "A", on_done=lambda sha, err: got.append("A"))
    q.run(p, lambda repo: "x", title="op", on_done=lambda r: got.append("op"))
    q.commit(p, "B", on_done=lambda sha, err: got.append("B"))
    q.shutdown()
    runner.complete(runner.calls[0])                    # in flight: still reports
    _pump(qapp, lambda: False, timeout=0.3)
    assert got == ["A"] and len(runner.calls) == 1
    q.commit(p, "late")                                 # after shutdown: ignored
    assert len(runner.calls) == 1 and not q.busy()
