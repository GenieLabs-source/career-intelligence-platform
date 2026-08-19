from __future__ import annotations

import re

# Curated, coaching-specific tag set. We deliberately do NOT let the model free-tag —
# a small controlled vocabulary keeps delivery consistent and on-brand.
# These map to ElevenLabs v3 Audio Tags used for scripted/expressive moments.
COACHING_TAGS = {
    "encourage": "[warm]",
    "celebrate": "[excited]",
    "empathize": "[reassuring]",
    "challenge": "[thoughtful]",
    "reflect": "[thoughtful]",
}

# Lightweight cue → moment heuristics. Intentionally conservative: when in doubt,
# add nothing (a clean sentence reads better than a wrongly-tagged one).
_CUES = [
    (re.compile(r"\b(congratulations|well done|great job|proud of you|that's huge)\b", re.I), "celebrate"),
    (re.compile(r"\b(i hear you|that sounds hard|it's okay|take your time|i understand)\b", re.I), "empathize"),
    (re.compile(r"\b(you've got this|keep going|you can do|let's do this|i believe)\b", re.I), "encourage"),
    (re.compile(r"\b(let's think|consider|on the other hand|but have you|pressure-test)\b", re.I), "challenge"),
]


def annotate(text: str, *, moment: str | None = None) -> str:
    """
    Prepend a single audio tag to expressive text for TTS.

    - If `moment` is given explicitly (e.g. a scripted greeting), use its tag.
    - Otherwise infer at most one moment from cue words.
    - If nothing matches, return the text untouched.

    NOTE: tags are only meaningful for the expressive (v3) TTS path. Live
    conversational turns run on the low-latency model where tags are ignored,
    so annotating there is harmless but a no-op.
    """
    if moment and moment in COACHING_TAGS:
        return f"{COACHING_TAGS[moment]} {text}".strip()

    for pattern, m in _CUES:
        if pattern.search(text):
            return f"{COACHING_TAGS[m]} {text}".strip()

    return text
