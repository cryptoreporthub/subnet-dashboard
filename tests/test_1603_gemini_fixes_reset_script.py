"""#1603 Gemini fixes: reset_accuracy_epoch.py must not silently replace a pending request (item 6)."""

from __future__ import annotations

import json
import sys

import pytest

from scripts import reset_accuracy_epoch

A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
B = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"


@pytest.fixture
def run(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data").mkdir()
    seen = []
    monkeypatch.setattr(
        reset_accuracy_epoch, "archive_predictions_epoch",
        lambda **kwargs: seen.append(kwargs["reset_request_id"]) or {"ok": True},
    )

    def invoke(*argv):
        monkeypatch.setattr(sys, "argv", ["reset_accuracy_epoch.py", "--no-heal", *argv])
        return reset_accuracy_epoch.main()

    invoke.seen = seen
    invoke.pending = tmp_path / "data" / ".pending_reset_id"
    return invoke


def test_mismatching_request_id_over_pending_is_refused(run, capsys):
    run.pending.write_text(A)

    assert run("--request-id", B) == 1

    err = json.loads(capsys.readouterr().err)
    assert A in json.dumps(err) and B in json.dumps(err)
    assert run.pending.read_text() == A
    assert run.seen == []


def test_same_request_id_resumes_pending(run):
    run.pending.write_text(A)

    assert run("--request-id", A) == 0
    assert run.seen == [A]


def test_new_flag_allows_replacing_pending_with_explicit_id(run):
    run.pending.write_text(A)

    assert run("--request-id", B, "--new") == 0
    assert run.seen == [B]


def test_explicit_request_id_recovers_corrupt_pending(run):
    run.pending.write_bytes(b"not-a-uuid")

    assert run("--request-id", B) == 0
    assert run.seen == [B]
