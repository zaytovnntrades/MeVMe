"""Grok second opinion: read-only, never changes a decision, never blocks the pipeline."""
import asyncio
import json

import httpx
import pytest

from app import grok
from app.grok import GrokError, GrokReviewer
from app.infra import Telegram
from conftest import AUTH, FakeAnalyst, make_analysis, wait_for
from test_pipeline_api import latest, send

AGREE = {"verdict": "AGREE", "own_decision": "LONG_SETUP", "confidence": 72,
         "concerns": ["resistance near TP2"], "summary": "Plan follows the supplied structure."}


def reviewer(reply=None, status=200, raw=None, seen=None, exc=None):
    def handler(req):
        if seen is not None:
            seen.append(req)
        if exc:
            raise exc
        content = raw if raw is not None else json.dumps(reply or AGREE)
        return httpx.Response(status, json={"model": "grok-4.7", "choices": [{"message": {"content": content}}]})
    return GrokReviewer("xai-test", transport=httpx.MockTransport(handler))


class TestParse:
    def test_accepts_fenced_json_and_clamps(self):
        out = grok.parse("Sure:\n```json\n" + json.dumps({**AGREE, "confidence": 140}) + "\n```")
        assert out["verdict"] == "AGREE" and out["confidence"] == 100

    @pytest.mark.parametrize("bad", ["no json here", '{"verdict": "MAYBE", "own_decision": "WAIT", "confidence": 5}',
                                     '{"verdict": "AGREE", "own_decision": "BUY", "confidence": 5}',
                                     '{"verdict": "AGREE", "own_decision": "WAIT"}'])
    def test_rejects_bad_replies(self, bad):
        with pytest.raises(GrokError):
            grok.parse(bad)

    def test_keeps_three_concerns(self):
        out = grok.parse(json.dumps({**AGREE, "concerns": ["a", "b", "c", "d"]}))
        assert out["concerns"] == ["a", "b", "c"]


class TestReviewer:
    def test_sends_plan_without_secrets(self):
        seen = []
        out = asyncio.run(reviewer(seen=seen).review({"symbol": "MNQ1!", "price": 21000}, {"decision": "LONG_SETUP"},
                                                     ["TP1 at least 2R"]))
        assert out["verdict"] == "AGREE" and out["model"] == "grok-4.7"
        req = seen[0]
        assert req.url.path == "/v1/chat/completions" and req.headers["authorization"] == "Bearer xai-test"
        body = json.loads(req.content)
        assert body["response_format"] == {"type": "json_object"}
        assert "secret" not in body["messages"][1]["content"]

    def test_http_error_becomes_grok_error(self):
        with pytest.raises(GrokError, match="HTTP 401"):
            asyncio.run(reviewer(status=401).review({}, {}, []))

    def test_timeout_becomes_grok_error(self):
        with pytest.raises(GrokError, match="no answer"):
            asyncio.run(reviewer(exc=httpx.ReadTimeout("slow")).review({}, {}, []))


class TestPipeline:
    def test_second_opinion_saved_and_decision_unchanged(self, make_client):
        disagree = {**AGREE, "verdict": "DISAGREE", "own_decision": "AVOID", "confidence": 80,
                    "concerns": ["long into resistance"]}
        seen = []
        c = make_client(grok=reviewer(disagree, seen=seen))
        an = latest(wait_for(c, send(c, "futures_scalp_mnq")))
        assert an["decision"] == "LONG_SETUP" and an["risk"]["verdict"] == "APPROVED"
        assert an["second_opinion"]["verdict"] == "DISAGREE"
        sent = json.loads(seen[0].content)["messages"][1]["content"]
        assert "test-webhook-secret" not in sent and '"proposed_plan"' in sent

    def test_failure_is_recorded_not_raised(self, make_client):
        c = make_client(grok=reviewer(status=500))
        an = latest(wait_for(c, send(c, "futures_scalp_mnq")))
        assert an["decision"] == "LONG_SETUP" and an["second_opinion"] == {"error": "xAI returned HTTP 500"}

    def test_not_called_for_wait(self, make_client):
        seen = []
        c = make_client(analyst=FakeAnalyst(make_analysis(decision="WAIT")), grok=reviewer(seen=seen))
        an = latest(wait_for(c, send(c, "futures_scalp_mnq")))
        assert an["second_opinion"] is None and seen == []

    def test_off_by_default(self, make_client):
        c = make_client()
        an = latest(wait_for(c, send(c, "futures_scalp_mnq")))
        assert an["second_opinion"] is None
        assert c.get("/api/status", headers=AUTH).json()["grok"]["review"] == "off"

    def test_notification_includes_grok_line(self, make_client):
        msgs = []
        tg = Telegram("1:A", "2", transport=httpx.MockTransport(
            lambda r: (msgs.append(json.loads(r.content)["text"]), httpx.Response(200, json={"ok": True}))[1]))
        c = make_client(telegram=tg, grok=reviewer())
        wait_for(c, send(c, "futures_scalp_mnq"))
        assert "Grok: AGREE (72), would say LONG_SETUP" in msgs[0]
        assert msgs[0].rstrip().endswith("No order was placed.")


def test_one_line():
    assert grok.one_line(None) is None
    assert grok.one_line({"error": "timeout"}) == "Grok: no second opinion (timeout)"
    line = grok.one_line({**AGREE, "verdict": "DISAGREE", "concerns": ["thin room"]})
    assert line.endswith("- thin room")
