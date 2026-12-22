# tests/test_model_check.py
from __future__ import annotations

import json
import logging
from datetime import date

import httpx
import pytest
import respx

import receptionist.model_check as mc
from receptionist.config import BusinessConfig, ModelCheckConfig
from receptionist.model_check import ModelUse, Probe, active_model, check_use, newer_models

TODAY = date(2026, 12, 22)


@pytest.fixture(autouse=True)
def _no_retry_delay(monkeypatch):
    monkeypatch.setattr(mc, "_RETRY_DELAY_SECONDS", 0)


def _use(model, probes, calls=None):
    async def probe(name):
        if calls is not None:
            calls.append(name)
        outcome = probes[name]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome
    return ModelUse("Email summary", "email.summary.model", model, "key", probe)


def _models(monkeypatch, models):
    async def fake(_key):
        if isinstance(models, Exception):
            raise models
        return models
    monkeypatch.setattr(mc, "list_models", fake)


async def _check(use, **kw):
    return await check_use(use, **{"today": TODAY, "warn_days": 90, "auto_replace": True, **kw})


def test_newer_models_stays_in_family_and_orders_by_version():
    available = dict.fromkeys([
        "gpt-realtime-2", "gpt-realtime-2.1", "gpt-realtime-2.10", "gpt-realtime-2.9",
        "gpt-realtime-3-mini", "gpt-live-1.2", "gpt-realtime-translate", "gpt-6-luna",
    ])
    assert newer_models("gpt-realtime-2.1", available, usable_until=TODAY) == [
        "gpt-realtime-2.10", "gpt-realtime-2.9",
    ]
    assert newer_models("gpt-realtime", available, usable_until=TODAY)[-1] == "gpt-realtime-2"


def test_newer_models_skips_models_that_are_also_retiring():
    available = {"gpt-7-luna": date(2027, 1, 5), "gpt-6.1-luna": None}
    assert newer_models(
        "gpt-6-luna", available, usable_until=date(2027, 3, 1),
    ) == ["gpt-6.1-luna"]


@pytest.mark.asyncio
async def test_retired_model_is_replaced_by_newest_that_passes(monkeypatch):
    _models(monkeypatch, {"gpt-5.4-mini": None, "gpt-6-mini": None})
    result = await _check(_use("gpt-5-mini", {
        "gpt-5-mini": Probe(False, gone=True), "gpt-6-mini": Probe(False, detail="HTTP 400"),
        "gpt-5.4-mini": Probe(True),
    }))
    assert result.replacements == {"gpt-5-mini": "gpt-5.4-mini"}
    assert "switched itself to gpt-5.4-mini" in result.notices[0].text.replace("\n", " ")


@pytest.mark.asyncio
async def test_switches_the_day_before_shutdown_even_if_still_answering(monkeypatch):
    _models(monkeypatch, {"gpt-6-luna": date(2026, 12, 23), "gpt-6.1-luna": None})
    result = await _check(_use("gpt-6-luna", {
        "gpt-6-luna": Probe(True), "gpt-6.1-luna": Probe(True),
    }))
    assert result.replacements == {"gpt-6-luna": "gpt-6.1-luna"}


@pytest.mark.asyncio
async def test_existing_replacement_is_kept_when_a_newer_one_appears(monkeypatch):
    _models(monkeypatch, {"gpt-5.4-mini": None, "gpt-6-mini": None})
    result = await _check(_use("gpt-5-mini", {
        "gpt-5-mini": Probe(False, gone=True), "gpt-5.4-mini": Probe(True), "gpt-6-mini": Probe(True),
    }), previous="gpt-5.4-mini")
    assert result.replacements == {"gpt-5-mini": "gpt-5.4-mini"}


@pytest.mark.asyncio
async def test_replacement_survives_model_list_outage(monkeypatch):
    _models(monkeypatch, httpx.ConnectError("down"))
    result = await _check(
        _use("gpt-5-mini", {"gpt-5-mini": Probe(False, gone=True)}), previous="gpt-5.4-mini",
    )
    assert result.replacements == {"gpt-5-mini": "gpt-5.4-mini"}


@pytest.mark.asyncio
async def test_auto_replace_off_only_alerts(monkeypatch):
    _models(monkeypatch, {"gpt-5.4-mini": None})
    result = await _check(
        _use("gpt-5-mini", {"gpt-5-mini": Probe(False, gone=True)}), auto_replace=False,
    )
    assert result.replacements == {}
    assert "not replaced automatically" in result.notices[0].text


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [Probe(False, detail="HTTP 401"), TimeoutError()])
async def test_failing_but_not_retired_model_alerts_without_switching(monkeypatch, failure):
    _models(monkeypatch, {"gpt-6-luna": None, "gpt-6.1-luna": None})
    calls = []
    result = await _check(_use("gpt-6-luna", {"gpt-6-luna": failure}, calls))
    assert calls == ["gpt-6-luna", "gpt-6-luna"]
    assert result.replacements == {}
    assert result.notices[0].key == "failing:gpt-6-luna"


@pytest.mark.asyncio
@pytest.mark.parametrize("shutdown,repeat", [(date(2027, 3, 1), 7), (date(2026, 12, 30), 1)])
async def test_upcoming_shutdown_warns_more_often_when_close(monkeypatch, shutdown, repeat):
    _models(monkeypatch, {"gpt-6-luna": shutdown, "gpt-6.1-luna": None})
    result = await _check(_use("gpt-6-luna", {"gpt-6-luna": Probe(True)}))
    notice = result.notices[0]
    assert shutdown.isoformat() in notice.text and "gpt-6.1-luna" in notice.text
    assert notice.repeat_days == repeat
    assert result.replacements == {}


@pytest.mark.asyncio
async def test_newer_model_is_suggested_once_and_never_auto_applied(monkeypatch):
    _models(monkeypatch, {"gpt-6-luna": None, "gpt-6.1-luna": None})
    result = await _check(_use("gpt-6-luna", {"gpt-6-luna": Probe(True)}))
    assert result.replacements == {}
    assert result.notices[0].problem is False
    assert result.notices[0].repeat_days is None


def test_active_model(tmp_path, caplog):
    path = tmp_path / "status.json"
    assert active_model("gpt-5-mini", path) == "gpt-5-mini"
    path.write_text(json.dumps({"replacements": {"gpt-5-mini": "gpt-5.4-mini"}}), encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="receptionist"):
        assert active_model("gpt-5-mini", path) == "gpt-5.4-mini"
    assert "gpt-5-mini is no longer available" in caplog.text
    assert active_model("gpt-6-luna", path) == "gpt-6-luna"


@pytest.mark.parametrize("content", ["{not json", "[]", '{"replacements": ["x"]}', '{"replacements": {"m": 3}}'])
def test_active_model_ignores_bad_status_file(tmp_path, content):
    path = tmp_path / "status.json"
    path.write_text(content, encoding="utf-8")
    assert active_model("m", path) == "m"


@pytest.mark.asyncio
@respx.mock
async def test_list_models_reads_shutdown_dates():
    respx.get("https://api.openai.com/v1/models").mock(return_value=httpx.Response(200, json={
        "data": [{"id": "a", "shutdown_date": "2027-06-01"}, {"id": "b", "shutdown_date": None}, {"id": "c"}],
    }))
    assert await mc.list_models("k") == {"a": date(2027, 6, 1), "b": None, "c": None}


@pytest.mark.asyncio
@pytest.mark.parametrize("status,expected", [
    (200, Probe(True)), (404, Probe(False, True, "HTTP 404")), (500, Probe(False, False, "HTTP 500")),
])
@respx.mock
async def test_probe_summary(status, expected):
    route = respx.post("https://api.openai.com/v1/chat/completions").mock(
        return_value=httpx.Response(status, json={}))
    assert await mc.probe_summary("k", "gpt-6-luna", "medium") == expected
    assert json.loads(route.calls[0].request.content)["reasoning_effort"] == "medium"


# ---------------------------------------------------------------------------
# run_check: status file and email
# ---------------------------------------------------------------------------


@pytest.fixture
def business(v2_yaml, monkeypatch):
    config = BusinessConfig.from_yaml_string(v2_yaml).model_copy(
        update={"model_check": ModelCheckConfig(alert_to=["ops@example.com"])})
    outbox = []

    async def fake_send(_config, subject, body):
        outbox.append((subject, body))

    monkeypatch.setattr(mc, "_send_email", fake_send)
    return config, outbox


def _uses(monkeypatch, *uses):
    async def fake(_config):
        return list(uses)
    monkeypatch.setattr(mc, "_model_uses", fake)


@pytest.mark.asyncio
async def test_retirement_is_saved_for_the_worker_and_emailed(tmp_path, monkeypatch, business):
    config, outbox = business
    path = tmp_path / "runtime" / "status.json"
    _models(monkeypatch, {"gpt-5.4-mini": None})
    _uses(monkeypatch, _use("gpt-5-mini", {
        "gpt-5-mini": Probe(False, gone=True), "gpt-5.4-mini": Probe(True)}))
    await mc.run_check(config, today=TODAY, path=path)
    assert active_model("gpt-5-mini", path) == "gpt-5.4-mini"
    assert outbox[0][0].startswith("ACTION NEEDED")


@pytest.mark.asyncio
async def test_replacement_is_saved_even_if_the_alert_email_fails(tmp_path, monkeypatch, business):
    config, _ = business
    path = tmp_path / "status.json"
    _models(monkeypatch, {"gpt-5.4-mini": None})
    _uses(monkeypatch, _use("gpt-5-mini", {
        "gpt-5-mini": Probe(False, gone=True), "gpt-5.4-mini": Probe(True)}))

    async def broken(*_a):
        raise RuntimeError("smtp down")

    monkeypatch.setattr(mc, "_send_email", broken)
    with pytest.raises(RuntimeError):
        await mc.run_check(config, today=TODAY, path=path)
    assert active_model("gpt-5-mini", path) == "gpt-5.4-mini"


@pytest.mark.asyncio
async def test_healthy_runs_stay_quiet_except_for_the_monthly_note(tmp_path, monkeypatch, business):
    config, outbox = business
    path = tmp_path / "status.json"
    _models(monkeypatch, {"gpt-6-luna": None})
    _uses(monkeypatch, _use("gpt-6-luna", {"gpt-6-luna": Probe(True)}))
    for day in (date(2026, 12, 1), date(2026, 12, 2), date(2026, 12, 30), date(2026, 12, 31)):
        await mc.run_check(config, today=day, path=path)
    assert len(outbox) == 2
    assert all("all OK" in subject for subject, _ in outbox)


@pytest.mark.asyncio
async def test_no_recipients_still_checks_and_replaces(tmp_path, monkeypatch, business):
    config, outbox = business
    config = config.model_copy(update={"model_check": ModelCheckConfig()})
    path = tmp_path / "status.json"
    _models(monkeypatch, {"gpt-5.4-mini": None})
    _uses(monkeypatch, _use("gpt-5-mini", {
        "gpt-5-mini": Probe(False, gone=True), "gpt-5.4-mini": Probe(True)}))
    await mc.run_check(config, today=TODAY, path=path)
    assert outbox == []
    assert active_model("gpt-5-mini", path) == "gpt-5.4-mini"


def test_alert_recipients_require_email_config(v2_yaml):
    data = BusinessConfig.from_yaml_string(v2_yaml).model_dump(by_alias=True)
    data["email"] = None
    data["messages"]["channels"] = [{"type": "file", "file_path": "./m/"}]
    data["model_check"] = {"alert_to": ["ops@example.com"]}
    with pytest.raises(ValueError, match="model_check.alert_to requires"):
        BusinessConfig.model_validate(data)
