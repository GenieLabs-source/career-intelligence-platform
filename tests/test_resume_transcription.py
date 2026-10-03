"""A scanned or photographed resume is read, or refused exactly as before.

The upload used to refuse every resume whose words are pixels: a scan, a phone
photo, a design-tool PDF that draws its text as shapes. Each is now shown to a
vision model inside the upload request. Every way that can fail - no provider
that can see a page, no time left before CloudFront's minute, an outage, a page
the model cannot read - ends in the refusal the upload always gave.
"""

from __future__ import annotations

import base64
import io
import json

import httpx
import pytest
from fastapi import BackgroundTasks, HTTPException, UploadFile
from starlette.datastructures import Headers

import career_dna_service.main as career_main
from ai_gateway import AIResponse, AnthropicProvider, OpenAICompatibleProvider
from ai_gateway.types import normalize_token_usage
from career_dna_service import cache
from career_dna_service.ingestion import transcription
from settings import Settings
from tests.test_resume_layouts import _column, _pdf_from_runs
from tests.test_resume_upload_api import (
    CLAIM_ID,
    CLAIM_STARTED_AT_US,
    _install_durable_handoff,
    _noop_authorize,
)

TRANSCRIBED = (
    "Asha Rao\nasha@example.com | Pune\nEXPERIENCE\n"
    "Senior Engineer, Beta Labs, 2019 - Present\n"
    "Cut p95 latency by 35% for the payments API.\n"
    "Led a team of 12 engineers across three time zones."
)
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


def _blank_pdf() -> bytes:
    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


# -- The gateway carries a page to either provider --------------------------------

PARTS = [
    {"type": "text", "text": "Transcribe this resume."},
    {"type": "image_url", "image_url": {"url": "data:image/png;base64,QUJD"}},
    {"type": "file", "file": {"filename": "cv.pdf", "file_data": "data:application/pdf;base64,REVG"}},
]


@pytest.mark.asyncio
async def test_anthropic_receives_pages_as_its_own_blocks():
    seen: dict = {}

    class Messages:
        async def create(self, **request):
            seen.update(request)

            class Block:
                text = "Asha Rao"

            class Response:
                content = [Block()]
                usage = None
                stop_reason = "end_turn"

            return Response()

    class Client:
        messages = Messages()

    config = Settings.from_env({"AI_PROVIDER": "anthropic", "ANTHROPIC_API_KEY": "sk-test-key"})
    provider = AnthropicProvider(config, client=Client())
    text_only = {"role": "user", "content": "plain"}

    await provider.generate(
        model="m", messages=[text_only, {"role": "user", "content": PARTS}],
        system="", max_tokens=10,
    )

    assert seen["messages"][0] is text_only
    assert seen["messages"][1]["content"] == [
        {"type": "text", "text": "Transcribe this resume."},
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "QUJD"}},
        {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": "REVG"}},
    ]


@pytest.mark.asyncio
async def test_openrouter_receives_the_parts_as_sent():
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={
            "id": "gen-1",
            "model": "vision-model",
            "choices": [{"message": {"content": "Asha Rao"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1700, "completion_tokens": 4},
        })

    config = Settings.from_env({"AI_PROVIDER": "openrouter", "AI_API_KEY": "sk-or-test"})
    provider = OpenAICompatibleProvider(
        config, client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    await provider.generate(
        model="vision-model", messages=[{"role": "user", "content": PARTS}],
        system="", max_tokens=10,
    )

    assert bodies[0]["messages"][-1]["content"] == PARTS


def test_a_usage_estimate_counts_a_page_not_its_base64():
    huge = "data:application/pdf;base64," + "A" * 400_000
    messages = [{"role": "user", "content": [
        {"type": "text", "text": "Transcribe this resume."},
        {"type": "file", "file": {"filename": "cv.pdf", "file_data": huge}},
    ]}]

    input_tokens, _output, metadata = normalize_token_usage(
        input_tokens=0, output_tokens=5, messages=messages, system="", response_text="x",
    )

    assert metadata["input_tokens_estimated"] is True
    assert input_tokens < 2_000  # one attachment, not 100,000 tokens of base64


# -- The transcription call ------------------------------------------------------------


class _VisionGateway:
    def __init__(self, text=TRANSCRIBED, metadata=None, provider="openrouter"):
        self.calls: list[dict] = []
        self._text = text
        self._metadata = metadata or {"finish_reason": "stop"}

        class config:  # noqa: N801 - mirrors the gateway attribute
            ai_provider = provider

        self.config = config

    def is_configured(self):
        return True

    async def generate(self, **kwargs):
        self.calls.append(kwargs)
        return AIResponse(
            text=self._text, provider="openrouter", model="vision-model",
            input_tokens=1700, output_tokens=120, metadata=dict(self._metadata),
        )


@pytest.mark.asyncio
async def test_a_scan_is_read_verbatim_by_the_transcription_model(monkeypatch):
    fake = _VisionGateway()
    monkeypatch.setattr(transcription, "gateway", fake)

    text = await transcription.transcribe_resume(b"%PDF-scan", "application/pdf", "cv.pdf")

    assert text == TRANSCRIBED
    call = fake.calls[0]
    assert call["task"] == "transcription"
    assert call["temperature"] == 0.0
    assert call["reasoning"] is False
    attachment = call["messages"][0]["content"][1]
    assert attachment["type"] == "file"
    assert attachment["file"]["filename"] == "cv.pdf"
    assert attachment["file"]["file_data"] == (
        "data:application/pdf;base64," + base64.b64encode(b"%PDF-scan").decode()
    )


@pytest.mark.asyncio
async def test_a_photo_is_sent_as_an_image(monkeypatch):
    fake = _VisionGateway()
    monkeypatch.setattr(transcription, "gateway", fake)

    await transcription.transcribe_resume(PNG, "image/png", "cv.png")

    attachment = fake.calls[0]["messages"][0]["content"][1]
    assert attachment["type"] == "image_url"
    assert attachment["image_url"]["url"].startswith("data:image/png;base64,")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "metadata"),
    [
        ("UNREADABLE", {"finish_reason": "stop"}),
        ("", {"finish_reason": "stop"}),
        (TRANSCRIBED, {"finish_reason": "length"}),
    ],
)
async def test_a_page_that_was_not_read_is_a_failure(monkeypatch, text, metadata):
    monkeypatch.setattr(transcription, "gateway", _VisionGateway(text, metadata))

    with pytest.raises(transcription.TranscriptionFailed):
        await transcription.transcribe_resume(b"%PDF-scan", "application/pdf")


@pytest.mark.asyncio
async def test_a_photo_larger_than_a_provider_takes_is_not_sent(monkeypatch):
    fake = _VisionGateway()
    monkeypatch.setattr(transcription, "gateway", fake)

    with pytest.raises(transcription.TranscriptionFailed):
        await transcription.transcribe_resume(b"\xff" * (5 * 1024 * 1024 + 1), "image/jpeg")
    assert fake.calls == []


def test_only_a_provider_that_takes_pages_is_asked(monkeypatch):
    monkeypatch.setattr(transcription, "gateway", _VisionGateway(provider="ollama"))
    assert transcription.can_transcribe() is False
    monkeypatch.setattr(transcription, "gateway", _VisionGateway(provider="openrouter"))
    assert transcription.can_transcribe() is True


# -- The upload --------------------------------------------------------------------


def _install_upload(monkeypatch):
    calls = _install_durable_handoff(monkeypatch)

    async def identity_epoch(_person_id):
        return 0

    async def claim_job(_person_id, job, *, retry=False):
        return {
            "action": "start",
            "job": {
                **job,
                "status": "processing",
                "attempt": 1,
                "claim_id": CLAIM_ID,
                "claim_started_at_us": CLAIM_STARTED_AT_US,
            },
            "reason": "new",
        }

    monkeypatch.setattr(career_main, "authorize_person", _noop_authorize)
    monkeypatch.setattr("memory.semantic.person_identity_epoch", identity_epoch)
    monkeypatch.setattr(cache, "claim_resume_job", claim_job)
    return calls


def _install_transcriber(monkeypatch, *, available=True, result=TRANSCRIBED):
    seen: list[tuple[str, str]] = []

    async def transcribe(data, media_type, filename=""):
        seen.append((media_type, filename))
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(transcription, "can_transcribe", lambda: available)
    monkeypatch.setattr(transcription, "transcribe_resume", transcribe)
    return seen


async def _upload(filename: str, content_type: str, data: bytes):
    return await career_main.upload_resume_file(
        BackgroundTasks(),
        person_id="scan-person",
        file=UploadFile(
            file=io.BytesIO(data), filename=filename,
            headers=Headers({"content-type": content_type}),
        ),
        upload_order=1,
        identity_epoch=0,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("filename", "content_type", "data", "media_type"),
    [
        ("scan.pdf", "application/pdf", _blank_pdf(), "application/pdf"),
        ("photo.png", "image/png", PNG, "image/png"),
        ("photo.jpg", "image/jpeg", b"\xff\xd8\xff\xe0" + b"\x00" * 64, "image/jpeg"),
    ],
)
async def test_a_picture_of_a_resume_is_queued_with_its_transcription(
    monkeypatch, filename, content_type, data, media_type,
):
    calls = _install_upload(monkeypatch)
    seen = _install_transcriber(monkeypatch, result="ﬁ" + TRANSCRIBED)

    response = await _upload(filename, content_type, data)

    assert response.status_code == 202
    assert seen == [(media_type, filename)]
    # The transcription passes the same normalisation every format does.
    assert calls["persist"][0]["resume_text"] == "fi" + TRANSCRIBED


@pytest.mark.asyncio
async def test_a_pdf_that_draws_its_words_is_read_as_a_picture(monkeypatch):
    calls = _install_upload(monkeypatch)
    seen = _install_transcriber(monkeypatch)
    drawn = _pdf_from_runs(_column(["Asha"], 40))

    response = await _upload("designed.pdf", "application/pdf", drawn)

    assert response.status_code == 202
    assert seen == [("application/pdf", "designed.pdf")]
    assert calls["persist"][0]["resume_text"] == TRANSCRIBED


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "setup",
    ["no_provider", "provider_error", "unreadable", "no_time_left"],
)
async def test_every_failure_to_read_a_scan_refuses_it_as_before(monkeypatch, setup):
    _install_upload(monkeypatch)
    if setup == "no_provider":
        seen = _install_transcriber(monkeypatch, available=False)
    elif setup == "provider_error":
        seen = _install_transcriber(monkeypatch, result=RuntimeError("HTTP 503"))
    elif setup == "unreadable":
        seen = _install_transcriber(
            monkeypatch, result=transcription.TranscriptionFailed("unreadable"),
        )
    else:
        seen = _install_transcriber(monkeypatch)
        monkeypatch.setattr(career_main, "_RESUME_UPLOAD_REQUEST_SECONDS", 5.0)

    with pytest.raises(HTTPException) as refusal:
        await _upload("scan.pdf", "application/pdf", _blank_pdf())

    assert refusal.value.status_code == 422
    assert "no selectable text" in refusal.value.detail
    if setup in {"no_provider", "no_time_left"}:
        assert seen == []


@pytest.mark.asyncio
async def test_a_drawn_pdf_that_cannot_be_read_keeps_the_too_short_message(monkeypatch):
    _install_upload(monkeypatch)
    _install_transcriber(monkeypatch, available=False)

    with pytest.raises(HTTPException) as refusal:
        await _upload("designed.pdf", "application/pdf", _pdf_from_runs(_column(["Asha"], 40)))

    assert refusal.value.status_code == 422
    assert "too short" in refusal.value.detail


@pytest.mark.asyncio
async def test_a_transcription_too_short_to_be_a_resume_is_refused(monkeypatch):
    _install_upload(monkeypatch)
    _install_transcriber(monkeypatch, result="Asha Rao")

    with pytest.raises(HTTPException) as refusal:
        await _upload("photo.png", "image/png", PNG)

    assert refusal.value.status_code == 422
    assert "too short" in refusal.value.detail


@pytest.mark.asyncio
async def test_a_short_transcription_of_a_scan_is_not_paid_for_twice(monkeypatch):
    _install_upload(monkeypatch)
    seen = _install_transcriber(monkeypatch, result="Asha Rao")

    with pytest.raises(HTTPException) as refusal:
        await _upload("scan.pdf", "application/pdf", _blank_pdf())

    assert refusal.value.status_code == 422
    assert "too short" in refusal.value.detail
    assert len(seen) == 1
