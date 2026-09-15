# AGENTS.md

Working agreement for humans and coding agents in this repository. Everything
here is a rule that has already cost us an incident or a rollback — it is not
generic advice.

---

## 1. Architecture you must not break by accident

| Concern | Owner | Notes |
|---|---|---|
| Career DNA graph | `career_dna_service` + Neo4j | ADR-001 makes Neo4j the primary store |
| Coaching, plans, follow-ups, billing | `brain_api` + Postgres/Redis | **no Neo4j dependency — keep it that way** |
| Voice | `voice_agent_service` | opt-in via `enable_voice_service` |
| Auth | `brain_api/google_auth.py` + `brain_api/password_auth.py` + `authn/` | Google sign-in and email/password sign-in mint the **same** signed session cookie; an unverified (password) email never links to another account's profile |
| Static UI | S3 + CloudFront | `iac/functions/spa-rewrite.js` decides what `/` serves |

`starity.co` is the marketing website and is **not** served from this repo.
`coach.starity.co` is the application subdomain. `ui/landing/` is this app's own
landing page — confirm which domain is meant before changing what `/` serves.

There is an unresolved tension: ADR-001 makes Neo4j the source of truth for
profiles, while `infra/postgres/migrations/004_profiles.sql` calls the Postgres
`profiles` table "single source of truth". Do not deepen either side without an
ADR that supersedes the other.

---

## 2. Secrets

- **Never** commit credentials. `iac/terraform.tfvars` is gitignored and holds
  `database_password`, `google_client_id`, and Neo4j credentials. Only
  `terraform.tfvars.example` — placeholders only — is tracked.
- Runtime secrets live in **AWS Secrets Manager** and reach containers through
  `valueFrom` in `iac/ecs.tf`. Do not add them to task-definition `environment`.
- Never print a secret to stdout, a log, a commit message, or a PR body. When a
  value must be verified, compare hashes or print only the key name.
- Do not paste live credentials into chat, issues, or agent transcripts. Put them
  straight into Secrets Manager:
  ```bash
  aws secretsmanager put-secret-value --secret-id <id> --region ap-south-1 \
    --secret-string '{"...":"..."}'
  ```
  If one is exposed anyway, rotate it — do not just delete the message.
- AWS S3 uses `R2Storage` with an explicitly enabled ECS task-role credential
  chain. Keep those credentials short-lived; **do not** create a long-lived IAM
  access key for a container. External Cloudflare R2 may use its scoped key pair.
- Before committing, check what you are actually staging:
  ```bash
  git diff --cached --name-only
  git diff --cached -S'-----BEGIN' -S'aws_secret' -S'password' --stat
  ```

---

## 3. Regex: use as little as possible

Regex is the most common source of silent wrongness in this repo's tooling. It
has already produced false findings during a migration audit here.

- **Prefer a real parser.** JSON → `json`. HTML → a parser or the DOM. Python
  structure → `ast`. URLs → `urllib.parse.urljoin`, never string concatenation.
- **Prefer plain string ops.** `startswith`, `endswith`, `in`, `split`,
  `removeprefix` are clearer and cannot backtrack.
- Reach for regex only when the input is genuinely a pattern, and then keep it
  short, anchored, and commented.
- **Never** validate identifiers with a regex whose character class you have not
  checked against real data. `^[a-z_]+` silently truncates `neo4j_uri` to `neo` —
  that produced three phantom "undeclared variable" findings here.
- If a regex spans more than one line or needs `re.DOTALL` to work, the input
  wants a parser.
- Regex results that drive a decision must be spot-checked against a known case
  before you act on them.

---

## 4. Git and branching

- `main` is the deploy trigger — `.github/workflows/deploy.yml` runs on push to
  `main` only. `career-dna-release` is the integration branch.
- **Never commit directly to `main`.** Branch, PR, review, merge.
- One branch per concern: `feat/…`, `fix/…`, `chore/…`, `docs/…`.
- Rebase or reset a topic branch onto the current release tip before opening a
  PR. Never force-push a shared branch.
- Commit messages: imperative subject under ~72 chars, then a body explaining
  **why**, what was verified, and what was deliberately not done. Reference the
  file and line when describing a bug.
- If a change is rejected or reverted, say so in the commit that reverts it and
  explain what the original reasoning missed.
- Before merging, the diff must be explainable line by line. "Wholesale copy of
  an upstream branch" is not a change you can defend — see §7.

---

## 5. Building and deploying

- **Apple Silicon:** always `docker build --platform linux/amd64 --load`. Fargate
  is x86_64, and an arm64 image fails with `exec format error`, exit 255, and no
  application logs. Without `--load`, buildx leaves the image in the cache and it
  never reaches the local store. Verify before pushing:
  ```bash
  docker image inspect <image> -f '{{.Os}}/{{.Architecture}}'   # want linux/amd64
  ```
- Only `brain-api` and `career-dna` deploy while `enable_voice_service = false`.
- Terraform ships the frontend (`aws_s3_object.frontend`); CI ships the backend.
  **They are separate deploys.** A backend change needs an image; a UI change
  needs `terraform apply`.
- `aws_ecs_service` does not have `ignore_changes = [task_definition]`. A
  `terraform apply` after a CI deploy will reset the running task definition. Fix
  this before the CI pipeline is ever used with versioned tags.
- **Never edit an applied migration.** `ensure_schema()` SHA-256s each file and
  refuses to start on mismatch, which crash-loops the task. Add a new migration.

---

## 6. Verifying that a deploy actually worked

`/health` is a liveness probe and will pass while the application is broken. It
passed here while `/openapi.json` returned 500 for every request.

Check the thing you changed:

```bash
curl -s https://coach.starity.co/api/brain/openapi.json | grep -c '<new-route>'
curl -s https://coach.starity.co/api/brain/ready | python3 -m json.tool
```

`/openapi.json` is public on both services, so it works without a session.
`/ready` reports each dependency and configuration flag separately — read the
body, not the status code.

For frontend changes, verify the URL **the browser actually requests**, not the
path you think the file lives at. A page served at `/` resolves relative assets
against the root; `curl`ing the real path will pass while every browser 403s.

---

## 7. Merging outside code

Derived from a real integration that reverted the GDPR erasure layer.

- Structural checks are not enough. Compare **definitions, imports, module
  constants, and the types in function signatures**. A port that brings a handler
  but not its Pydantic model breaks schema generation at runtime, not at import.
- "We have not touched this file" does not mean upstream is newer. Establish
  direction against a shared baseline before taking anything.
- Port additions; do not accept deletions you cannot explain.
- Copying a file wholesale is a decision about every line in it.
- Run the suite before and after. A regression that only shows as a test count is
  still a regression.

---

## 8. Testing

```bash
python3 -m pytest -q --ignore-glob='*browser*'      # fast suite
python3 -m pytest -q                                # includes browser tests
```

Baseline is **680 passed / 2 failed**. The two failures are container-packaging
tests (`COPY test_support/` missing from the brain_api Dockerfile since
`a7f94cb`) and pre-date current work. Any *new* failure is yours.

Never weaken a test to make it pass. If a test encodes a security property —
erasure guards, prompt-injection guards, ownership checks — treat a failure as a
finding, not an obstacle.
