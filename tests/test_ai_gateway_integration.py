from __future__ import annotations

import asyncio
import json
import os
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from ai_gateway import AIGateway, EmbeddingGateway
from settings import Settings
from test_support.fake_ai_server import create_server


pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_AI_GATEWAY_INTEGRATION") != "1",
    reason="Set RUN_AI_GATEWAY_INTEGRATION=1 to run the local HTTP provider integration test",
)


@contextmanager
def _provider_stub():
    requests: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length) or b"{}")
            requests.append({"path": self.path, "body": body})

            if self.path == "/v1/chat/completions":
                payload = {
                    "choices": [{
                        "message": {"content": '{"career_fit": 0.91}'},
                        "finish_reason": "stop",
                    }],
                    "usage": {"prompt_tokens": 8, "completion_tokens": 6},
                }
            elif self.path == "/v1/embeddings":
                payload = {"data": [{"index": 0, "embedding": [0.1, 0.2, 0.3]}]}
            else:
                self.send_error(404)
                return

            encoded = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, format, *args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1", requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_settings_to_real_http_generation_and_embedding_flow():
    with _provider_stub() as (base_url, requests):
        config = Settings.from_env({
            "AI_PROVIDER": "openai_compatible",
            "AI_BASE_URL": base_url,
            "AI_MODEL_MATCHING": "portable-chat-model",
            "EMBEDDING_PROVIDER": "openai_compatible",
            "EMBEDDING_BASE_URL": base_url,
            "EMBEDDING_MODEL": "portable-embedding-model",
            "EMBEDDING_DIMENSIONS": "3",
            "NEO4J_VECTOR_DIMENSIONS": "3",
        })

        async def run_flow():
            parsed, response = await AIGateway(config).generate_json(
                task="matching",
                system="Return JSON",
                user="Match this CV to this job",
            )
            vector = await EmbeddingGateway(config).embed("Senior platform engineer")
            return parsed, response, vector

        parsed, response, vector = asyncio.run(run_flow())

    assert parsed == {"career_fit": 0.91}
    assert response.provider == "openai_compatible"
    assert response.model == "portable-chat-model"
    assert response.total_tokens == 14
    assert vector == [0.1, 0.2, 0.3]
    assert requests[0]["body"]["messages"][0]["role"] == "system"
    assert requests[1]["body"]["model"] == "portable-embedding-model"


def test_anthropic_adapter_uses_the_same_gateway_contract_over_real_http():
    server = create_server()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        config = Settings.from_env({
            "AI_PROVIDER": "anthropic",
            "AI_API_KEY": "integration-anthropic-key",
            "AI_BASE_URL": f"http://127.0.0.1:{server.server_port}",
            "AI_MODEL_MATCHING": "fake-anthropic-model",
        })

        parsed, response = asyncio.run(AIGateway(config).generate_json(
            task="matching",
            system="You are the Job Match Intelligence Engine.",
            user=(
                "Job title: Senior Backend Platform Engineer\n"
                "Career DNA evidence: Senior Backend Engineer with Python, FastAPI, "
                "and platform reliability experience.\n"
                "Score all 11 dimensions and return JSON now."
            ),
        ))
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert parsed["overall_score"] == 50
    assert parsed["evidence_coverage"]["percentage"] == 57
    assert len(parsed["dimensions"]) == 11
    assert response.provider == "anthropic"
    assert response.model == "fake-anthropic-model"
    assert response.total_tokens == 200
    assert server.requests[0]["path"] == "/v1/messages"
