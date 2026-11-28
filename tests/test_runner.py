import asyncio

from scalper.classifier import Classification
from scalper.config import Config
from scalper.runner import Runner


class FakeClassifier:
    def __init__(self, errors):
        self.errors = list(errors)
        self.calls = 0

    async def classify(self, item):
        self.calls += 1
        err = self.errors.pop(0) if self.errors else ""
        return Classification(uid=item.uid, requested_at=0, decided_at=0.5, model_requested="m",
                              model_served="x/y", ok=not err, error=err)


def make_runner(classifier):
    runner = Runner(Config(), [], store=None, http=None, market=None, classifier=classifier)
    slept = []

    async def fake_sleep(seconds):
        slept.append(seconds)

    runner._sleep = fake_sleep
    return runner, slept


def test_preflight_waits_while_key_is_rejected():
    clf = FakeClassifier(["AuthenticationError: 401 bad key", "AuthenticationError: 401 bad key", ""])
    runner, slept = make_runner(clf)
    asyncio.run(runner.wait_for_llm())
    assert clf.calls == 3 and slept == [300, 300]


def test_preflight_does_not_block_on_transient_errors():
    clf = FakeClassifier(["APITimeoutError: Request timed out."])
    runner, slept = make_runner(clf)
    asyncio.run(runner.wait_for_llm())
    assert clf.calls == 1 and slept == []


def test_config_paths_from_env(monkeypatch):
    monkeypatch.setenv("SCALPER_DB_PATH", "/data/x.sqlite")
    monkeypatch.setenv("SCALPER_REPORT_EVERY_S", "60")
    cfg = Config()
    assert cfg.db_path == "/data/x.sqlite" and cfg.log_path == "/data/run.log" and cfg.report_every_s == 60
