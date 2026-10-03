"""Read a resume that exists only as a picture: a scan, a photo, a drawn PDF.

The text parsers find nothing in these - the words are pixels, or outlines a
design tool drew instead of storing text - so the upload used to refuse them
and ask for the original document. A vision model reads the page instead and
writes its lines out, and everything downstream treats that transcription as
the resume: extraction quotes it, and the provenance gate checks against it.

Any failure here is reported to the caller, which refuses the upload with the
same message it always used, so a resume this cannot read is no worse off.
"""

from __future__ import annotations

import base64
import logging
import time

from ai_gateway import gateway, was_truncated

logger = logging.getLogger("resume_transcription")

# Providers whose chat API takes an image or a PDF inside a message.
_ATTACHMENT_PROVIDERS = frozenset({"anthropic", "openai", "openrouter"})
# Anthropic's per-image ceiling; a larger photo is refused before it is sent.
_MAX_IMAGE_BYTES = 5 * 1024 * 1024
# A two-page resume transcribes to two or three thousand tokens. The ceiling
# leaves room for a dense CV without letting a runaway answer bill for long.
_MAX_OUTPUT_TOKENS = 8000
_UNREADABLE = "UNREADABLE"

TRANSCRIPTION_INSTRUCTIONS = f"""You transcribe resumes from images.

Write out every word printed on the pages, exactly as printed:
- one printed line per output line, in reading order; on a page with columns,
  read the left column top to bottom, then the next column
- keep names, numbers, dates, punctuation, email addresses and links exactly
  as printed; do not correct, translate, summarise or reword anything
- keep each section heading on its own line
- output only the transcription: no commentary, no markdown, no notes
- if the pages do not show a resume or cannot be read, output exactly {_UNREADABLE}"""


class TranscriptionFailed(RuntimeError):
    """The picture could not be turned into the resume's text."""


def can_transcribe() -> bool:
    """Is a provider configured that can be shown a page?"""
    provider = str(getattr(gateway.config, "ai_provider", "")).strip().lower()
    return provider in _ATTACHMENT_PROVIDERS and gateway.is_configured()


def _attachment(data: bytes, media_type: str, filename: str) -> dict:
    encoded = base64.b64encode(data).decode("ascii")
    url = f"data:{media_type};base64,{encoded}"
    if media_type.startswith("image/"):
        return {"type": "image_url", "image_url": {"url": url}}
    return {"type": "file", "file": {"filename": filename or "resume.pdf", "file_data": url}}


async def transcribe_resume(data: bytes, media_type: str, filename: str = "") -> str:
    """The resume's text, read from a picture of it."""
    if media_type.startswith("image/") and len(data) > _MAX_IMAGE_BYTES:
        raise TranscriptionFailed("image is larger than the provider accepts")

    started = time.perf_counter()
    response = await gateway.generate(
        task="transcription",
        system=TRANSCRIPTION_INSTRUCTIONS,
        messages=[{
            "role": "user",
            "content": [
                {"type": "text", "text": "Transcribe this resume."},
                _attachment(data, media_type, filename),
            ],
        }],
        max_tokens=_MAX_OUTPUT_TOKENS,
        # Copying what is printed has one right answer, and thinking would be
        # billed against the same ceiling the transcription needs.
        temperature=0.0,
        reasoning=False,
    )
    text = response.text.strip()
    if was_truncated(response):
        outcome = "truncated"
    elif not text or text.startswith(_UNREADABLE):
        outcome = "unreadable"
    else:
        outcome = "ok"
    metadata = response.metadata or {}
    logger.info(
        "resume_transcription outcome=%s media_type=%s model=%s input_tokens=%s "
        "output_tokens=%s cost_usd=%s chars=%d ms=%d",
        outcome,
        media_type,
        response.model,
        response.input_tokens,
        response.output_tokens,
        metadata.get("estimated_cost_usd", "unknown"),
        len(text),
        int((time.perf_counter() - started) * 1000),
    )
    if outcome != "ok":
        raise TranscriptionFailed(f"transcription {outcome}")
    return text
