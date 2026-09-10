// ── UNIQUENESS CONSTRAINTS ─────────────────────────────────────────────────
CREATE CONSTRAINT person_id IF NOT EXISTS
  FOR (p:Person) REQUIRE p.id IS UNIQUE;

CREATE CONSTRAINT skill_canonical_id IF NOT EXISTS
  FOR (s:Skill) REQUIRE s.canonical_id IS UNIQUE;

// A skill is identified by what the candidate called it, so that a term the
// taxonomy has never heard of still has an identity. s.taxonomy_id carries the
// optional link into SKILL_TAXONOMY and is deliberately NOT unique: many
// skills legitimately share one taxonomy concept.
CREATE CONSTRAINT skill_id IF NOT EXISTS
  FOR (s:Skill) REQUIRE s.id IS UNIQUE;

CREATE CONSTRAINT employer_canonical_id IF NOT EXISTS
  FOR (e:Employer) REQUIRE e.canonical_id IS UNIQUE;

CREATE CONSTRAINT role_id IF NOT EXISTS
  FOR (r:Role) REQUIRE r.id IS UNIQUE;

CREATE CONSTRAINT degree_id IF NOT EXISTS
  FOR (d:Degree) REQUIRE d.id IS UNIQUE;

CREATE CONSTRAINT achievement_id IF NOT EXISTS
  FOR (a:Achievement) REQUIRE a.id IS UNIQUE;

CREATE CONSTRAINT certification_id IF NOT EXISTS
  FOR (c:Certification) REQUIRE c.id IS UNIQUE;

CREATE CONSTRAINT additional_evidence_id IF NOT EXISTS
  FOR (ae:AdditionalEvidence) REQUIRE ae.id IS UNIQUE;

CREATE CONSTRAINT resume_source_id IF NOT EXISTS
  FOR (rs:ResumeSource) REQUIRE rs.id IS UNIQUE;

CREATE CONSTRAINT resume_ingest_job_id IF NOT EXISTS
  FOR (job:ResumeIngestJob) REQUIRE job.id IS UNIQUE;

CREATE CONSTRAINT institution_canonical_id IF NOT EXISTS
  FOR (i:Institution) REQUIRE i.canonical_id IS UNIQUE;

CREATE CONSTRAINT career_stage_id IF NOT EXISTS
  FOR (cs:CareerStage) REQUIRE cs.id IS UNIQUE;

// ── LOOKUP INDEXES ─────────────────────────────────────────────────────────
CREATE INDEX person_email IF NOT EXISTS
  FOR (p:ProfessionalProfile) ON (p.email);

CREATE INDEX role_title_canonical IF NOT EXISTS
  FOR (r:Role) ON (r.title_canonical);

CREATE INDEX role_seniority IF NOT EXISTS
  FOR (r:Role) ON (r.seniority_band);

CREATE INDEX role_function IF NOT EXISTS
  FOR (r:Role) ON (r.function_canonical);

CREATE INDEX skill_category IF NOT EXISTS
  FOR (s:Skill) ON (s.category);

CREATE INDEX career_stage_type IF NOT EXISTS
  FOR (cs:CareerStage) ON (cs.stage_type);

CREATE INDEX employer_industry IF NOT EXISTS
  FOR (e:Employer) ON (e.industry);

// ── VECTOR INDEXES (Neo4j 5.x) ─────────────────────────────────────────────
// Dimension is substituted from NEO4J_VECTOR_DIMENSIONS at service startup.
CREATE VECTOR INDEX person_embedding IF NOT EXISTS
  FOR (p:Person) ON (p.embedding)
  OPTIONS { indexConfig: {
    `vector.dimensions`: {{NEO4J_VECTOR_DIMENSIONS}},
    `vector.similarity_function`: 'cosine'
  }};

CREATE VECTOR INDEX role_embedding IF NOT EXISTS
  FOR (r:Role) ON (r.title_embedding)
  OPTIONS { indexConfig: {
    `vector.dimensions`: {{NEO4J_VECTOR_DIMENSIONS}},
    `vector.similarity_function`: 'cosine'
  }};

CREATE VECTOR INDEX skill_embedding IF NOT EXISTS
  FOR (s:Skill) ON (s.embedding)
  OPTIONS { indexConfig: {
    `vector.dimensions`: {{NEO4J_VECTOR_DIMENSIONS}},
    `vector.similarity_function`: 'cosine'
  }};
