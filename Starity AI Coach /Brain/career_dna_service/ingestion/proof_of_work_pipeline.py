from __future__ import annotations

"""
Pipeline 5 — Proof of Work Ingestion
Fetches verified external signals and writes them to Career DNA as ProofOfWork nodes.

Supported platforms (Phase 1):
  - GitHub — repos, stars, forks, contribution count, languages, pinned projects
  - YouTube — channel, subscriber count, video titles (if public playlist accessible)
  - Manual upload — project description, URL, role, impact (self-reported, lower confidence)

Confidence model:
  - GitHub verified (API) = 0.95
  - YouTube verified (API) = 0.90
  - Manual self-reported   = 0.50
"""

from typing import Any, Literal
import httpx

from ..graph.neo4j_client import run_write, run_query

GITHUB_API = "https://api.github.com"
YOUTUBE_API = "https://www.googleapis.com/youtube/v3"

Platform = Literal["github", "youtube", "manual"]


# ── GitHub ────────────────────────────────────────────────────────────────────

async def fetch_github_profile(username: str, token: str | None = None) -> dict[str, Any]:
    """Fetch GitHub public profile + top repos. Token optional but avoids rate limits."""
    headers = {"Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    async with httpx.AsyncClient(timeout=15) as client:
        # User profile
        profile_resp = await client.get(f"{GITHUB_API}/users/{username}", headers=headers)
        if profile_resp.status_code == 404:
            raise ValueError(f"GitHub user '{username}' not found.")
        if profile_resp.status_code == 403:
            raise ValueError("GitHub API rate limit hit. Provide a personal access token.")
        profile_resp.raise_for_status()
        profile = profile_resp.json()

        # Top repos (sorted by stars, non-fork, public only)
        repos_resp = await client.get(
            f"{GITHUB_API}/users/{username}/repos",
            headers=headers,
            params={"sort": "stargazers_count", "per_page": 20, "type": "public"},
        )
        repos_resp.raise_for_status()
        all_repos = repos_resp.json()

        # Separate owned vs forked
        owned = [r for r in all_repos if not r.get("fork")]
        forked = [r for r in all_repos if r.get("fork")]

        top_repos = []
        for repo in owned[:10]:
            top_repos.append({
                "name": repo["name"],
                "description": repo.get("description", ""),
                "stars": repo.get("stargazers_count", 0),
                "forks": repo.get("forks_count", 0),
                "language": repo.get("language"),
                "url": repo["html_url"],
                "topics": repo.get("topics", []),
                "is_fork": False,
            })

        # Languages across repos
        lang_counts: dict[str, int] = {}
        for repo in owned:
            lang = repo.get("language")
            if lang:
                lang_counts[lang] = lang_counts.get(lang, 0) + 1

    return {
        "username": username,
        "name": profile.get("name", username),
        "bio": profile.get("bio", ""),
        "public_repos": profile.get("public_repos", 0),
        "followers": profile.get("followers", 0),
        "total_stars": sum(r["stars"] for r in top_repos),
        "top_repos": top_repos,
        "languages": lang_counts,
        "profile_url": profile.get("html_url", f"https://github.com/{username}"),
        "company": profile.get("company", ""),
        "contributions_approx": profile.get("public_repos", 0) * 10,  # rough proxy
    }


async def ingest_github(
    person_id: str,
    username: str,
    token: str | None = None,
) -> dict[str, Any]:
    """Fetch GitHub data and write ProofOfWork nodes to Career DNA."""
    profile = await fetch_github_profile(username, token)

    # Write platform connection
    await run_write(
        """
        MERGE (p:Person {id: $person_id})
        MERGE (plt:PlatformConnection {person_id: $person_id, platform: 'github'})
        SET plt.username        = $username,
            plt.profile_url     = $profile_url,
            plt.public_repos    = $public_repos,
            plt.followers       = $followers,
            plt.total_stars     = $total_stars,
            plt.languages       = $languages,
            plt.verified        = true,
            plt.confidence      = 0.95,
            plt.ingested_at     = datetime(),
            plt.schema_version  = 1
        MERGE (p)-[:HAS_PLATFORM]->(plt)
        """,
        {
            "person_id": person_id,
            "username": username,
            "profile_url": profile["profile_url"],
            "public_repos": profile["public_repos"],
            "followers": profile["followers"],
            "total_stars": profile["total_stars"],
            "languages": list(profile["languages"].keys()),
        },
    )

    # Write each top repo as a ProofOfWork node
    repos_written = 0
    for repo in profile["top_repos"]:
        # Only write repos with meaningful signal (stars OR description)
        if repo["stars"] == 0 and not repo.get("description"):
            continue

        await run_write(
            """
            MERGE (p:Person {id: $person_id})
            MERGE (pow:ProofOfWork {person_id: $person_id, platform: 'github', external_id: $repo_name})
            SET pow.title           = $title,
                pow.description     = $description,
                pow.url             = $url,
                pow.stars           = $stars,
                pow.forks           = $forks,
                pow.language        = $language,
                pow.topics          = $topics,
                pow.platform        = 'github',
                pow.verified        = true,
                pow.confidence      = 0.95,
                pow.ingested_at     = datetime(),
                pow.schema_version  = 1
            MERGE (p)-[:HAS_PROOF_OF_WORK]->(pow)
            """,
            {
                "person_id": person_id,
                "repo_name": f"{username}/{repo['name']}",
                "title": repo["name"],
                "description": repo.get("description", ""),
                "url": repo["url"],
                "stars": repo["stars"],
                "forks": repo["forks"],
                "language": repo.get("language"),
                "topics": repo.get("topics", []),
            },
        )
        repos_written += 1

    return {
        "status": "ok",
        "person_id": person_id,
        "platform": "github",
        "username": username,
        "repos_written": repos_written,
        "total_stars": profile["total_stars"],
        "languages": profile["languages"],
        "confidence": 0.95,
    }


# ── Manual proof of work ──────────────────────────────────────────────────────

async def ingest_manual_proof(
    person_id: str,
    title: str,
    description: str,
    url: str | None,
    proof_type: str,  # "project", "publication", "award", "certification", "case_study"
    impact: str | None = None,
    metrics: dict | None = None,
) -> dict[str, Any]:
    """Write a self-reported proof of work. Lower confidence (0.50) — not API-verified."""

    valid_types = {"project", "publication", "award", "certification", "case_study", "other"}
    if proof_type not in valid_types:
        raise ValueError(f"proof_type must be one of {valid_types}")

    await run_write(
        """
        MERGE (p:Person {id: $person_id})
        CREATE (pow:ProofOfWork {
            person_id:      $person_id,
            platform:       'manual',
            external_id:    randomUUID(),
            title:          $title,
            description:    $description,
            url:            $url,
            proof_type:     $proof_type,
            impact:         $impact,
            verified:       false,
            confidence:     0.50,
            ingested_at:    datetime(),
            schema_version: 1
        })
        MERGE (p)-[:HAS_PROOF_OF_WORK]->(pow)
        """,
        {
            "person_id": person_id,
            "title": title,
            "description": description,
            "url": url,
            "proof_type": proof_type,
            "impact": impact,
        },
    )

    return {
        "status": "ok",
        "person_id": person_id,
        "platform": "manual",
        "title": title,
        "proof_type": proof_type,
        "confidence": 0.50,
        "note": "Self-reported — not externally verified. Confidence will increase when verified.",
    }


async def get_proof_of_work(person_id: str) -> dict[str, Any]:
    """Return all proof of work nodes for a person."""
    rows = await run_query(
        """
        MATCH (p:Person {id: $person_id})-[:HAS_PROOF_OF_WORK]->(pow:ProofOfWork)
        RETURN {
            title:          pow.title,
            description:    pow.description,
            url:            pow.url,
            platform:       pow.platform,
            proof_type:     pow.proof_type,
            stars:          pow.stars,
            forks:          pow.forks,
            language:       pow.language,
            topics:         pow.topics,
            verified:       pow.verified,
            confidence:     pow.confidence,
            ingested_at:    toString(pow.ingested_at)
        } AS pow
        ORDER BY pow.confidence DESC, pow.stars DESC
        """,
        {"person_id": person_id},
    )

    items = [dict(r["pow"]) for r in rows]
    platforms_connected = list({i["platform"] for i in items if i["platform"] != "manual"})

    return {
        "person_id": person_id,
        "total": len(items),
        "platforms_connected": platforms_connected,
        "items": items,
    }


async def get_platform_connections(person_id: str) -> list[dict]:
    """Return all platform connections (GitHub, YouTube, etc.) for a person."""
    rows = await run_query(
        """
        MATCH (p:Person {id: $person_id})-[:HAS_PLATFORM]->(plt:PlatformConnection)
        RETURN {
            platform:       plt.platform,
            username:       plt.username,
            profile_url:    plt.profile_url,
            verified:       plt.verified,
            confidence:     plt.confidence,
            ingested_at:    toString(plt.ingested_at)
        } AS plt
        """,
        {"person_id": person_id},
    )
    return [dict(r["plt"]) for r in rows]
