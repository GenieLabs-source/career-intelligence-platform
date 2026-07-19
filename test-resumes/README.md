# Test Resumes

Use these resumes to manually validate local Career DNA extraction, the intelligence layer, and Brain match behavior.

The `.txt` files are the readable source versions. Matching `.docx` files are generated from the same content so they can be uploaded through the current UI file picker, which accepts `.pdf` and `.docx`.

Suggested flow:

1. Start the stack with `docker compose up --build`.
2. Open `http://localhost:3000`.
3. Sign in as a job seeker.
4. Upload one of the `.docx` files from this folder.
5. Confirm the profile/resume summary contains the expected role, skills, achievements, metrics, education, and certifications.
6. Run Career DNA / Brain job matching and confirm AI-scored matches show the Brain AI badge and reasonable alignment.

## Expected Signals

| File | Main Purpose | Expected Career DNA Signals |
| --- | --- | --- |
| `01-senior-backend-engineer.docx` | Strong backend/platform profile | Senior Backend Engineer, Python, FastAPI, PostgreSQL, Redis, Docker, Neo4j, latency metric `38%`, AWS cert |
| `02-growth-product-manager.docx` | Product/growth profile | Principal Product Manager, roadmap, experimentation, SQL, activation metric `24%`, MBA |
| `03-data-analyst.docx` | Analytics profile | Data Analyst, SQL, Python, Pandas, Tableau, cohort analysis, dashboard automation metric `12 hours/week` |
| `04-career-switcher.docx` | Incomplete/weak profile edge case | Support to junior data transition, partial project evidence, should produce lower confidence and missing-data gaps |
| `05-ai-generalist-unmapped-evidence.docx` | No-data-loss edge case | Hybrid AI/program role, odd tools, portfolio and community evidence that should be preserved as additional/misc evidence if not canonical |

For deterministic validation, use the automated test commands in the root `README.md`. These files are for realistic manual and end-to-end local testing.
