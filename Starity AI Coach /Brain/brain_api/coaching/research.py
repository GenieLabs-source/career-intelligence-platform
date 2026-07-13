from __future__ import annotations

import json
import os
from typing import Any

import httpx

SERPAPI_KEY = os.environ.get("SERPAPI_KEY", "")


async def web_search(query: str, *, num_results: int = 5) -> list[dict]:
    """Search the web via SerpAPI and return structured results."""
    if not SERPAPI_KEY:
        return []
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.get(
                "https://serpapi.com/search.json",
                params={
                    "q": query,
                    "api_key": SERPAPI_KEY,
                    "num": num_results,
                    "hl": "en",
                },
            )
            r.raise_for_status()
            data = r.json()

        results = []
        for item in data.get("organic_results", [])[:num_results]:
            results.append({
                "title": item.get("title", ""),
                "snippet": item.get("snippet", ""),
                "link": item.get("link", ""),
            })

        # Include answer box / knowledge panel if available
        if data.get("answer_box"):
            ab = data["answer_box"]
            results.insert(0, {
                "title": ab.get("title", "Answer"),
                "snippet": ab.get("answer") or ab.get("snippet") or ab.get("result", ""),
                "link": ab.get("link", ""),
                "type": "answer_box",
            })

        return results
    except Exception:
        return []


RESEARCH_TOOLS = [
    {
        "name": "web_search",
        "description": (
            "Search the web for current, real-time information. Use this when you need: "
            "current salary data, course pricing, visa requirements, company-specific info, "
            "certification costs, job market trends, practitioner recommendations, "
            "or any factual data that changes over time. "
            "Always search before giving specific numbers about costs, salaries, or requirements."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "The search query. Be specific — include location, role, year when relevant.",
                },
            },
            "required": ["query"],
        },
    },
]


async def execute_tool(name: str, input_data: dict) -> str:
    """Execute a research tool and return the result as a string."""
    if name == "web_search":
        results = await web_search(input_data.get("query", ""))
        if not results:
            return "No search results found. Proceed with your existing knowledge."
        formatted = []
        for r in results:
            formatted.append(f"**{r['title']}**\n{r['snippet']}\n{r.get('link', '')}")
        return "\n\n".join(formatted)
    return "Unknown tool."
