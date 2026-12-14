"""The judge asks again when the model returns no verdict, instead of scoring the answer as incorrect."""
from types import SimpleNamespace

from research_qa.evaluate import judge


def client(replies):
    calls = []

    def create(**kw):
        calls.append(kw)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=replies[len(calls) - 1]))])

    return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))), calls


Q = {"type": "text_fact", "question": "q", "answer": "a"}


def test_an_empty_reply_is_asked_again():
    c, calls = client(["", '{"verdict": "correct", "reason": "ok"}'])
    assert judge.judge_with_openai(c, "gpt-5-mini", Q, "a") == {"verdict": "correct", "reason": "ok"}
    assert len(calls) == 2 and calls[0]["max_completion_tokens"] >= 2000


def test_no_verdict_after_every_attempt_is_reported():
    c, calls = client([""] * judge.JUDGE_ATTEMPTS)
    assert judge.judge_with_openai(c, "gpt-5-mini", Q, "a") == {"verdict": "incorrect",
                                                                  "reason": "judge returned no verdict"}
    assert len(calls) == judge.JUDGE_ATTEMPTS


def test_json_that_is_not_an_object_is_asked_again():
    c, calls = client(["null", "[]", '{"verdict": "correct", "reason": "ok"}'])
    assert judge.judge_with_openai(c, "gpt-5-mini", Q, "a")["verdict"] == "correct" and len(calls) == 3


def test_only_reasoning_deployments_skip_temperature():
    for name, reasoning in (("gpt-5-mini", True), ("o3", True), ("o4-mini", True), ("openai-gpt-4o", False),
                            ("gpt-4.1", False)):
        c, calls = client(['{"verdict": "correct", "reason": "ok"}'])
        judge.judge_with_openai(c, name, Q, "a")
        assert ("temperature" not in calls[0]) == reasoning, name
