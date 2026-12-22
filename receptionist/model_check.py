# receptionist/model_check.py
"""Daily check that the configured OpenAI models still work.

Run by a timer as `python -m receptionist.model_check`. For the voice model and
the call-summary model it reads OpenAI's published shutdown date, makes a live
test request, and looks for a newer model in the same family. Problems are
emailed to `model_check.alert_to`. When a model is retired, a tested replacement
is recorded in STATUS_PATH and the worker uses it from the next call on.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Awaitable, Callable

import aiohttp
import httpx
from dotenv import load_dotenv

from receptionist.config import BusinessConfig, load_config

logger = logging.getLogger("receptionist")

DEFAULT_CONFIG_DIR = Path("config/businesses")
STATUS_PATH = Path("runtime/model_status.json")

_API = "https://api.openai.com/v1"
_REALTIME_URL = "wss://api.openai.com/v1/realtime"
_TIMEOUT_SECONDS = 20.0
_RETRY_DELAY_SECONDS = 5.0
# Switch the day before a shutdown so no call lands on a dead model.
_SWITCH_LEAD = timedelta(days=1)
_URGENT_DAYS = 14
_HEARTBEAT_DAYS = 30

_VERSIONED_RE = re.compile(r"^(gpt(?:-[a-z]+)*)-(\d+(?:\.\d+)?)((?:-[a-z]+)*)$")
_UNVERSIONED_RE = re.compile(r"^gpt(?:-[a-z]+)+$")


# ---------------------------------------------------------------------------
# Worker side
# ---------------------------------------------------------------------------


def _read_status(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        logger.warning(
            "model status file unreadable; using configured models",
            extra={"component": "model_check"},
        )
        return {}


def active_model(configured: str, path: Path | None = None) -> str:
    """The model to use: `configured`, or its replacement if it was retired."""
    replacements = _read_status(path or STATUS_PATH).get("replacements")
    replacement = replacements.get(configured) if isinstance(replacements, dict) else None
    if not isinstance(replacement, str) or not replacement:
        return configured
    logger.warning(
        "model %s is no longer available; using %s until the business config is updated",
        configured, replacement, extra={"component": "model_check"},
    )
    return replacement


# ---------------------------------------------------------------------------
# OpenAI requests
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Probe:
    ok: bool
    gone: bool = False
    detail: str = ""


async def list_models(api_key: str) -> dict[str, date | None]:
    """Model id -> published shutdown date, for every model the key can use."""
    async with httpx.AsyncClient(timeout=_TIMEOUT_SECONDS) as client:
        resp = await client.get(
            f"{_API}/models", headers={"Authorization": f"Bearer {api_key}"},
        )
    resp.raise_for_status()
    models: dict[str, date | None] = {}
    for item in resp.json()["data"]:
        raw = item.get("shutdown_date")
        models[item["id"]] = date.fromisoformat(raw) if raw else None
    return models


async def probe_summary(api_key: str, model: str, effort: str | None) -> Probe:
    body: dict = {"model": model, "messages": [{"role": "user", "content": "Reply with OK."}]}
    if effort:
        body["reasoning_effort"] = effort
    async with httpx.AsyncClient(timeout=_TIMEOUT_SECONDS) as client:
        resp = await client.post(
            f"{_API}/chat/completions", json=body,
            headers={"Authorization": f"Bearer {api_key}"},
        )
    if resp.status_code == 200:
        return Probe(ok=True)
    return Probe(ok=False, gone=resp.status_code == 404, detail=f"HTTP {resp.status_code}")


async def probe_voice(api_key: str, model: str, effort: str | None) -> Probe:
    """Open a Realtime session and apply the configured effort; no audio is generated."""
    timeout = aiohttp.ClientTimeout(total=_TIMEOUT_SECONDS)
    async with aiohttp.ClientSession(timeout=timeout) as http:
        async with http.ws_connect(
            _REALTIME_URL, params={"model": model},
            headers={"Authorization": f"Bearer {api_key}"},
        ) as ws:
            event = await ws.receive_json(timeout=_TIMEOUT_SECONDS)
            if event.get("type") == "session.created" and effort:
                await ws.send_json({
                    "type": "session.update",
                    "session": {"type": "realtime", "reasoning": {"effort": effort}},
                })
                event = await ws.receive_json(timeout=_TIMEOUT_SECONDS)
    if event.get("type") in ("session.created", "session.updated"):
        return Probe(ok=True)
    code = str((event.get("error") or {}).get("code") or event.get("type") or "unknown")
    return Probe(ok=False, gone=code == "model_not_found", detail=code)


# ---------------------------------------------------------------------------
# Evaluation
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ModelUse:
    label: str
    setting: str
    model: str
    api_key: str
    probe: Callable[[str], Awaitable[Probe]]


@dataclass(frozen=True)
class Notice:
    key: str
    text: str
    problem: bool = True
    # Days before the same notice is emailed again; None means only once.
    repeat_days: int | None = 1


@dataclass
class CheckResult:
    notices: list[Notice] = field(default_factory=list)
    replacements: dict[str, str] = field(default_factory=dict)
    healthy: list[str] = field(default_factory=list)


def _family(model: str) -> tuple[str, str, tuple[int, ...]] | None:
    """Split an id into (prefix, suffix, version); None for ids we can't order."""
    if match := _VERSIONED_RE.match(model):
        version = tuple(int(part) for part in match.group(2).split("."))
        return match.group(1), match.group(3), version
    if _UNVERSIONED_RE.match(model):
        return model, "", (0,)
    return None


def newer_models(
    model: str, available: dict[str, date | None], *, usable_until: date,
) -> list[str]:
    """Same-family models newer than `model`, newest first."""
    family = _family(model)
    if family is None:
        return []
    found = []
    for candidate, shutdown in available.items():
        other = _family(candidate)
        if other is None or other[:2] != family[:2] or other[2] <= family[2]:
            continue
        if shutdown is None or shutdown > usable_until:
            found.append((other[2], candidate))
    return [name for _, name in sorted(found, reverse=True)]


async def _probe(use: ModelUse, model: str) -> Probe:
    """Probe with one retry, so a network blip does not raise an alert."""
    result = Probe(ok=False)
    for attempt in range(2):
        if attempt:
            await asyncio.sleep(_RETRY_DELAY_SECONDS)
        try:
            result = await use.probe(model)
        except Exception as e:  # noqa: BLE001 — any failure is a failed test
            result = Probe(ok=False, detail=type(e).__name__)
        if result.ok or result.gone:
            break
    return result


async def check_use(
    use: ModelUse, *, today: date, warn_days: int, auto_replace: bool,
    previous: str | None = None,
) -> CheckResult:
    result = CheckResult()
    try:
        available = await list_models(use.api_key)
    except Exception as e:  # noqa: BLE001 — the live test below still runs
        logger.warning(
            "model check: could not list models: %s", type(e).__name__,
            extra={"component": "model_check"},
        )
        available = {}
    shutdown = available.get(use.model)
    newer = newer_models(
        use.model, available, usable_until=today + timedelta(days=warn_days),
    )
    current = await _probe(use, use.model)

    if current.gone or (shutdown is not None and shutdown <= today + _SWITCH_LEAD):
        candidates = [previous] if previous in newer else []
        candidates += [name for name in newer if name != previous]
        if auto_replace:
            for candidate in candidates:
                if (await _probe(use, candidate)).ok:
                    result.replacements[use.model] = candidate
                    result.notices.append(Notice(
                        f"replaced:{use.model}:{candidate}",
                        f"{use.label}: {use.model} is no longer available. The receptionist switched "
                        f"itself to {candidate}, which passed a live test. Make a test call, "
                        f"then set {use.setting} to {candidate} in the business config.",
                        repeat_days=7,
                    ))
                    return result
            if not available and previous:
                # OpenAI's model list was unreachable; keep the known-good choice.
                result.replacements[use.model] = previous
        result.notices.append(Notice(
            f"retired:{use.model}",
            f"{use.label}: {use.model} is no longer available and was not replaced automatically. "
            f"Set {use.setting} to a current model now."
            + (f" Candidates: {', '.join(candidates)}." if candidates else ""),
        ))
        return result

    if not current.ok:
        result.notices.append(Notice(
            f"failing:{use.model}",
            f"{use.label}: a live test of {use.model} failed ({current.detail}). "
            "The model has not been retired, so check the API key, billing, "
            f"{use.setting}, and OpenAI's status page.",
        ))
        return result

    if shutdown is not None and shutdown <= today + timedelta(days=warn_days):
        days = (shutdown - today).days
        result.notices.append(Notice(
            f"retiring:{use.model}",
            f"{use.label}: OpenAI shuts down {use.model} on {shutdown.isoformat()} "
            f"({days} days). "
            + (f"Newest replacement: {newer[0]}." if newer else "No newer version found; pick one."),
            repeat_days=1 if days <= _URGENT_DAYS else 7,
        ))
    elif newer:
        result.notices.append(Notice(
            f"newer:{use.model}:{newer[0]}",
            f"{use.label}: {newer[0]} is available. You are on {use.model}, which still "
            "works. Try the new one on a test call before switching.",
            problem=False, repeat_days=None,
        ))
    result.healthy.append(f"{use.label}: {use.model} passed a live test.")
    return result


# ---------------------------------------------------------------------------
# Per-business run
# ---------------------------------------------------------------------------


async def _model_uses(config: BusinessConfig) -> list[ModelUse]:
    from receptionist.voice_auth import resolve_voice_bearer_async

    voice = config.voice
    voice_key = await resolve_voice_bearer_async(voice.auth) or os.environ["OPENAI_API_KEY"]
    uses = [ModelUse(
        "Phone voice", "voice.model", voice.model, voice_key,
        lambda model: probe_voice(voice_key, model, voice.reasoning_effort),
    )]
    summary = config.email.summary if config.email else None
    if summary and summary.enabled and config.email.triggers.on_call_end:
        summary_key = os.environ[summary.api_key_env]
        uses.append(ModelUse(
            "Email summary", "email.summary.model", summary.model, summary_key,
            lambda model: probe_summary(summary_key, model, summary.reasoning_effort),
        ))
    return uses


def _due(notice: Notice, sent: dict[str, str], today: date) -> bool:
    last = sent.get(notice.key)
    if last is None:
        return True
    if notice.repeat_days is None:
        return False
    return (today - date.fromisoformat(last)).days >= notice.repeat_days


async def _send_email(config: BusinessConfig, subject: str, body: str) -> None:
    from receptionist.email.sender import EmailSendError
    from receptionist.messaging.channels.email import _build_sender
    from receptionist.messaging.retry import RetryPolicy, retry_with_backoff

    sender = _build_sender(config.email)
    await retry_with_backoff(
        lambda: sender.send(
            from_=config.email.from_, to=config.model_check.alert_to,
            subject=subject, body_text=body, body_html=None,
        ),
        RetryPolicy(),
        is_transient=lambda e: isinstance(e, EmailSendError) and e.transient,
    )


def _write_status(path: Path, status: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(status, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(path)


async def run_check(
    config: BusinessConfig, *, today: date | None = None, path: Path | None = None,
) -> CheckResult:
    today = today or datetime.now(timezone.utc).date()
    path = path or STATUS_PATH
    cfg = config.model_check
    status = await asyncio.to_thread(_read_status, path)
    replacements = dict(status.get("replacements") or {})
    sent = dict(status.get("sent") or {})

    uses = await _model_uses(config)
    results = await asyncio.gather(*(
        check_use(
            use, today=today, warn_days=cfg.warn_days,
            auto_replace=cfg.auto_replace, previous=replacements.get(use.model),
        )
        for use in uses
    ))
    total = CheckResult()
    for use, result in zip(uses, results):
        total.notices += result.notices
        total.healthy += result.healthy
        total.replacements.update(result.replacements)
        replacements.pop(use.model, None)
    replacements.update(total.replacements)
    status["replacements"] = replacements
    status["checked_at"] = datetime.now(timezone.utc).isoformat()
    # Save replacements before emailing: a mail failure must not block the switch.
    await asyncio.to_thread(_write_status, path, status)

    for notice in total.notices:
        logger.log(
            logging.WARNING if notice.problem else logging.INFO,
            "model check: %s", notice.text, extra={"component": "model_check"},
        )
    if not cfg.alert_to:
        return total

    due = [n for n in total.notices if _due(n, sent, today)]
    heartbeat_key = f"heartbeat:{config.business.name}"
    heartbeat = Notice(heartbeat_key, "", problem=False, repeat_days=_HEARTBEAT_DAYS)
    if not due and not _due(heartbeat, sent, today):
        return total
    if any(n.problem for n in due):
        subject = f"ACTION NEEDED: AI receptionist model check [{config.business.name}]"
    elif due:
        subject = f"Newer AI model available [{config.business.name}]"
    else:
        subject = f"AI receptionist model check: all OK [{config.business.name}]"
    lines = [n.text for n in due] + total.healthy
    lines.append(
        "This check runs daily and emails only when something changes, plus an "
        f"all-OK note every {_HEARTBEAT_DAYS} days. If those notes stop, the check has stopped."
    )
    await _send_email(config, subject, "\n\n".join(lines))
    for notice in [*due, heartbeat]:
        sent[notice.key] = today.isoformat()
    status["sent"] = sent
    await asyncio.to_thread(_write_status, path, status)
    return total


async def _run_all(paths: list[Path]) -> int:
    exit_code = 0
    for config_path in paths:
        try:
            result = await run_check(load_config(config_path))
        except Exception:
            logger.exception(
                "model check failed for %s", config_path.stem,
                extra={"component": "model_check"},
            )
            exit_code = 2
            continue
        for line in [*result.healthy, *(n.text for n in result.notices)]:
            print(f"[{config_path.stem}] {line}")
        if any(n.problem for n in result.notices):
            exit_code = max(exit_code, 1)
    return exit_code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m receptionist.model_check",
        description="Check that the configured OpenAI models still work.",
    )
    parser.add_argument(
        "--business",
        help="YAML filename stem. Default: RECEPTIONIST_CONFIG, else every business.",
    )
    args = parser.parse_args(argv)
    load_dotenv(".env.local")
    load_dotenv(".env")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)

    name = args.business or os.environ.get("RECEPTIONIST_CONFIG")
    paths = sorted(DEFAULT_CONFIG_DIR.glob("*.yaml"))
    if name:
        paths = [p for p in paths if p.stem == name]
    if not paths:
        print(f"No config found for {name or DEFAULT_CONFIG_DIR}", file=sys.stderr)
        return 2
    return asyncio.run(_run_all(paths))


if __name__ == "__main__":
    sys.exit(main())
