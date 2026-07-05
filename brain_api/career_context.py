from __future__ import annotations

from typing import Any


def merge_career_dna_summary(provided: Any, fetched: str) -> str:
    provided_text = str(provided or "").strip()
    fetched_text = str(fetched or "").strip()
    no_graph = "No Career DNA available yet."

    if provided_text and fetched_text and fetched_text != no_graph:
        if fetched_text in provided_text:
            return provided_text
        return f"{provided_text}\n\nGraph Career DNA:\n{fetched_text}"
    if provided_text:
        return provided_text
    return fetched_text or no_graph
