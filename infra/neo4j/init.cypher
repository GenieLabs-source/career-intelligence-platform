// ── UNIQUENESS CONSTRAINTS ─────────────────────────────────────────────────
CREATE CONSTRAINT person_id IF NOT EXISTS
  FOR (p:Person) REQUIRE p.id IS UNIQUE;

CREATE CONSTRAINT skill_canonical_id IF NOT EXISTS
  FOR (s:Skill) REQUIRE s.canonical_id IS UNIQUE;

CREATE CONSTRAINT employer_canonical_id IF NOT EXISTS
  FOR (e:Employer) REQUIRE e.canonical_id IS UNIQUE;

CREATE CONSTRAINT role_id IF NOT EXISTS
  FOR (r:Role) REQUIRE r.id IS UNIQUE;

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
// 1536-dim = OpenAI text-embedding-3-large, cosine similarity
CREATE VECTOR INDEX person_embedding IF NOT EXISTS
  FOR (p:Person) ON (p.embedding)
  OPTIONS { indexConfig: {
    `vector.dimensions`: 1536,
    `vector.similarity_function`: 'cosine'
  }};

CREATE VECTOR INDEX role_embedding IF NOT EXISTS
  FOR (r:Role) ON (r.title_embedding)
  OPTIONS { indexConfig: {
    `vector.dimensions`: 1536,
    `vector.similarity_function`: 'cosine'
  }};

CREATE VECTOR INDEX skill_embedding IF NOT EXISTS
  FOR (s:Skill) ON (s.embedding)
  OPTIONS { indexConfig: {
    `vector.dimensions`: 1536,
    `vector.similarity_function`: 'cosine'
  }};
