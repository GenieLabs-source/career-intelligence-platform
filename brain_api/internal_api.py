from __future__ import annotations

import os
from typing import Any
from urllib.parse import quote

import httpx

from authn import SessionConfig, internal_service_headers
from settings import settings as app_settings


_session_config = SessionConfig.from_settings(app_settings)


def career_dna_service_url() -> str:
    configured = os.getenv("CAREER_DNA_SERVICE_URL")
    if configured:
        return configured.rstrip("/")
    if os.getenv("POSTGRES_HOST") in {"127.0.0.1", "localhost", "::1"}:
        return "http://127.0.0.1:8001"
    return "http://career_dna_service:8001"


def career_service_headers() -> dict[str, str]:
    return internal_service_headers(_session_config)


def _path_segment(value: Any) -> str:
    return quote(str(value), safe="")


class CareerDNAAPI:
    """Single authenticated HTTP boundary from Brain to Career DNA."""

    async def _request(
        self,
        method: str,
        path: str,
        *,
        timeout: float,
        **kwargs: Any,
    ) -> httpx.Response:
        async with httpx.AsyncClient(
            timeout=timeout,
            headers=career_service_headers(),
        ) as client:
            request = getattr(client, method)
            return await request(f"{career_dna_service_url()}{path}", **kwargs)

    async def get_profile(
        self,
        person_id: str,
        *,
        timeout: float = 10,
        fallback_to_summary: bool = True,
    ) -> httpx.Response:
        person = _path_segment(person_id)
        response = await self._request(
            "get",
            f"/career-dna/profile/{person}",
            timeout=timeout,
        )
        if response.status_code == 404 and fallback_to_summary:
            return await self.get_summary(person_id, timeout=timeout)
        return response

    async def get_summary(
        self,
        person_id: str,
        *,
        timeout: float = 10,
    ) -> httpx.Response:
        return await self._request(
            "get",
            f"/career-dna/{_path_segment(person_id)}",
            timeout=timeout,
        )

    async def get_narrative(
        self,
        person_id: str,
        *,
        timeout: float = 10,
    ) -> httpx.Response:
        return await self._request(
            "get",
            f"/career-dna/narrative/{_path_segment(person_id)}",
            timeout=timeout,
        )

    async def get_trajectory(
        self,
        payload: dict[str, Any],
        *,
        timeout: float = 10,
    ) -> httpx.Response:
        return await self._request(
            "post",
            "/career-dna/trajectory",
            timeout=timeout,
            json=payload,
        )

    async def get_skill_gap(
        self,
        candidate_id: str,
        target_role: str,
        *,
        timeout: float = 10,
    ) -> httpx.Response:
        return await self._request(
            "get",
            "/career-dna/skill-gap",
            timeout=timeout,
            params={
                "candidate_id": candidate_id,
                "target_role": target_role,
            },
        )

    async def find_referral_candidates(
        self,
        payload: dict[str, Any],
        *,
        timeout: float = 20,
    ) -> httpx.Response:
        return await self._request(
            "post",
            "/referrals/find-candidates",
            timeout=timeout,
            json=payload,
        )

    async def save_shortlist_candidate(
        self,
        jd_id: str,
        payload: dict[str, Any],
        *,
        timeout: float = 20,
    ) -> httpx.Response:
        return await self._request(
            "post",
            f"/jd/{_path_segment(jd_id)}/shortlist",
            timeout=timeout,
            json=payload,
        )

    async def get_shortlist(
        self,
        jd_id: str,
        *,
        timeout: float = 10,
    ) -> httpx.Response:
        return await self._request(
            "get",
            f"/jd/{_path_segment(jd_id)}/shortlist",
            timeout=timeout,
        )

    async def get_company_analytics(
        self,
        company_id: str,
        *,
        timeout: float = 10,
    ) -> httpx.Response:
        return await self._request(
            "get",
            f"/company/{_path_segment(company_id)}/analytics",
            timeout=timeout,
        )


career_dna_api = CareerDNAAPI()
