from __future__ import annotations

# Canonical skill taxonomy — seed set covering the most common roles.
# Format: canonical_id → {name, category, aliases}
# Source: O*NET framework categories + common tech/business skill vocabulary.
# Full O*NET CSV load can replace/extend this in Phase 2 data ops.

SKILL_TAXONOMY: dict[str, dict] = {
    # ── Engineering ───────────────────────────────────────────────────────────
    "skill:python":             {"name": "Python",              "category": "engineering", "aliases": ["python3", "python programming", "py", "python2"]},
    "skill:javascript":         {"name": "JavaScript",          "category": "engineering", "aliases": ["js", "javascript programming", "ecmascript", "es6", "es2015"]},
    "skill:typescript":         {"name": "TypeScript",          "category": "engineering", "aliases": ["ts", "typescript programming"]},
    "skill:java":               {"name": "Java",                "category": "engineering", "aliases": ["java programming", "java development", "jvm"]},
    "skill:golang":             {"name": "Go",                  "category": "engineering", "aliases": ["golang", "go programming", "go language"]},
    "skill:rust":               {"name": "Rust",                "category": "engineering", "aliases": ["rust programming", "rust language"]},
    "skill:c-plus-plus":        {"name": "C++",                 "category": "engineering", "aliases": ["cpp", "c plus plus", "c++"]},
    "skill:c-sharp":            {"name": "C#",                  "category": "engineering", "aliases": ["csharp", "c sharp", ".net c#", "dotnet c#"]},
    "skill:ruby":               {"name": "Ruby",                "category": "engineering", "aliases": ["ruby programming", "ruby on rails language"]},
    "skill:scala":              {"name": "Scala",               "category": "engineering", "aliases": ["scala programming"]},
    "skill:swift":              {"name": "Swift",               "category": "engineering", "aliases": ["swift programming", "ios swift"]},
    "skill:kotlin":             {"name": "Kotlin",              "category": "engineering", "aliases": ["kotlin programming", "android kotlin"]},
    "skill:react":              {"name": "React",               "category": "engineering", "aliases": ["reactjs", "react.js", "react js"]},
    "skill:nextjs":             {"name": "Next.js",             "category": "engineering", "aliases": ["next js", "nextjs framework"]},
    "skill:nodejs":             {"name": "Node.js",             "category": "engineering", "aliases": ["node js", "nodejs", "node"]},
    "skill:django":             {"name": "Django",              "category": "engineering", "aliases": ["django framework", "django python"]},
    "skill:fastapi":            {"name": "FastAPI",             "category": "engineering", "aliases": ["fast api", "fastapi python"]},
    "skill:flask":              {"name": "Flask",               "category": "engineering", "aliases": ["flask python", "flask framework"]},
    "skill:spring-boot":        {"name": "Spring Boot",         "category": "engineering", "aliases": ["springboot", "spring framework", "spring"]},
    "skill:sql":                {"name": "SQL",                 "category": "engineering", "aliases": ["structured query language", "database querying", "mysql", "postgresql", "postgres", "sql server", "t-sql", "pl-sql", "plsql"]},
    "skill:nosql":              {"name": "NoSQL",               "category": "engineering", "aliases": ["no sql", "non-relational databases", "document databases"]},
    "skill:mongodb":            {"name": "MongoDB",             "category": "engineering", "aliases": ["mongo", "mongo db"]},
    "skill:redis":              {"name": "Redis",               "category": "engineering", "aliases": ["redis cache", "redis db"]},
    "skill:neo4j":              {"name": "Neo4j",               "category": "engineering", "aliases": ["neo4j graph", "graph database"]},
    "skill:elasticsearch":      {"name": "Elasticsearch",       "category": "engineering", "aliases": ["elastic search", "elk stack", "opensearch"]},
    "skill:kafka":              {"name": "Apache Kafka",        "category": "engineering", "aliases": ["kafka", "kafka streaming", "apache kafka"]},
    "skill:docker":             {"name": "Docker",              "category": "engineering", "aliases": ["docker containers", "containerization", "dockerfile"]},
    "skill:kubernetes":         {"name": "Kubernetes",          "category": "engineering", "aliases": ["k8s", "kube", "container orchestration"]},
    "skill:aws":                {"name": "AWS",                 "category": "engineering", "aliases": ["amazon web services", "amazon aws", "aws cloud"]},
    "skill:gcp":                {"name": "GCP",                 "category": "engineering", "aliases": ["google cloud platform", "google cloud", "gcloud"]},
    "skill:azure":              {"name": "Microsoft Azure",     "category": "engineering", "aliases": ["azure cloud", "ms azure", "azure devops"]},
    "skill:terraform":          {"name": "Terraform",           "category": "engineering", "aliases": ["terraform iac", "infrastructure as code terraform"]},
    "skill:git":                {"name": "Git",                 "category": "engineering", "aliases": ["git version control", "github", "gitlab", "version control"]},
    "skill:ci-cd":              {"name": "CI/CD",               "category": "engineering", "aliases": ["continuous integration", "continuous deployment", "cicd", "jenkins", "github actions", "gitlab ci"]},
    "skill:rest-api":           {"name": "REST API",            "category": "engineering", "aliases": ["restful api", "rest apis", "api design", "http api"]},
    "skill:graphql":            {"name": "GraphQL",             "category": "engineering", "aliases": ["graph ql", "graphql api"]},
    "skill:microservices":      {"name": "Microservices",       "category": "engineering", "aliases": ["microservice architecture", "service mesh"]},
    "skill:system-design":      {"name": "System Design",       "category": "engineering", "aliases": ["distributed systems design", "architecture design", "software architecture"]},
    "skill:data-structures":    {"name": "Data Structures & Algorithms", "category": "engineering", "aliases": ["dsa", "algorithms", "data structures", "competitive programming"]},

    # ── Data & ML ─────────────────────────────────────────────────────────────
    "skill:machine-learning":   {"name": "Machine Learning",   "category": "data", "aliases": ["ml", "machine learning engineering", "supervised learning", "unsupervised learning"]},
    "skill:deep-learning":      {"name": "Deep Learning",      "category": "data", "aliases": ["dl", "neural networks", "deep neural networks", "ann"]},
    "skill:nlp":                {"name": "NLP",                "category": "data", "aliases": ["natural language processing", "text processing", "language models"]},
    "skill:computer-vision":    {"name": "Computer Vision",    "category": "data", "aliases": ["cv", "image processing", "image recognition", "object detection"]},
    "skill:pytorch":            {"name": "PyTorch",            "category": "data", "aliases": ["pytorch framework", "torch"]},
    "skill:tensorflow":         {"name": "TensorFlow",         "category": "data", "aliases": ["tf", "tensorflow framework", "keras"]},
    "skill:scikit-learn":       {"name": "Scikit-learn",       "category": "data", "aliases": ["sklearn", "scikit learn"]},
    "skill:pandas":             {"name": "Pandas",             "category": "data", "aliases": ["pandas python", "dataframes"]},
    "skill:numpy":              {"name": "NumPy",              "category": "data", "aliases": ["numpy", "numerical python"]},
    "skill:data-analysis":      {"name": "Data Analysis",      "category": "data", "aliases": ["data analytics", "data exploration", "eda", "exploratory data analysis"]},
    "skill:data-visualization": {"name": "Data Visualization", "category": "data", "aliases": ["data viz", "tableau", "power bi", "matplotlib", "plotly", "seaborn"]},
    "skill:sql-analytics":      {"name": "SQL Analytics",      "category": "data", "aliases": ["analytical sql", "bigquery", "redshift", "snowflake", "dbt"]},
    "skill:spark":              {"name": "Apache Spark",       "category": "data", "aliases": ["spark", "pyspark", "spark sql", "databricks"]},
    "skill:statistics":         {"name": "Statistics",         "category": "data", "aliases": ["statistical analysis", "probability", "statistical modeling", "hypothesis testing"]},
    "skill:a-b-testing":        {"name": "A/B Testing",        "category": "data", "aliases": ["ab testing", "experimentation", "split testing", "controlled experiments"]},
    "skill:llm":                {"name": "LLM Engineering",    "category": "data", "aliases": ["large language models", "llm", "gpt", "claude", "generative ai", "prompt engineering", "rag"]},
    "skill:mlops":              {"name": "MLOps",              "category": "data", "aliases": ["ml ops", "ml operations", "model deployment", "model serving"]},

    # ── Product ───────────────────────────────────────────────────────────────
    "skill:product-management":  {"name": "Product Management",   "category": "product", "aliases": ["product manager", "pm", "product ownership", "product owner", "po"]},
    "skill:product-strategy":    {"name": "Product Strategy",     "category": "product", "aliases": ["product vision", "product roadmap strategy", "product direction"]},
    "skill:roadmap-planning":    {"name": "Roadmap Planning",     "category": "product", "aliases": ["product roadmap", "roadmapping", "feature planning", "product planning"]},
    "skill:user-research":       {"name": "User Research",        "category": "product", "aliases": ["customer research", "user interviews", "user studies", "ux research"]},
    "skill:user-stories":        {"name": "User Stories",         "category": "product", "aliases": ["epics", "acceptance criteria", "requirements writing", "prds"]},
    "skill:agile":               {"name": "Agile",                "category": "product", "aliases": ["scrum", "kanban", "agile methodology", "sprint planning", "agile development"]},
    "skill:stakeholder-management": {"name": "Stakeholder Management", "category": "product", "aliases": ["stakeholder alignment", "executive communication", "cross-functional leadership"]},
    "skill:metrics-kpis":        {"name": "Metrics & KPIs",       "category": "product", "aliases": ["kpis", "metrics", "north star metric", "product metrics", "okrs"]},
    "skill:go-to-market":        {"name": "Go-to-Market",         "category": "product", "aliases": ["gtm", "go to market strategy", "product launch", "market launch"]},
    "skill:pricing-strategy":    {"name": "Pricing Strategy",     "category": "product", "aliases": ["pricing", "monetization", "pricing models", "revenue strategy"]},

    # ── Design ────────────────────────────────────────────────────────────────
    "skill:ux-design":           {"name": "UX Design",          "category": "design", "aliases": ["user experience design", "ux", "user experience"]},
    "skill:ui-design":           {"name": "UI Design",          "category": "design", "aliases": ["user interface design", "ui", "visual design", "interface design"]},
    "skill:figma":               {"name": "Figma",              "category": "design", "aliases": ["figma design", "figma prototyping"]},
    "skill:design-systems":      {"name": "Design Systems",     "category": "design", "aliases": ["design system", "component library", "style guide"]},
    "skill:prototyping":         {"name": "Prototyping",        "category": "design", "aliases": ["wireframing", "mockups", "low fidelity", "high fidelity prototype"]},
    "skill:accessibility":       {"name": "Accessibility",      "category": "design", "aliases": ["a11y", "wcag", "aria", "accessible design"]},

    # ── Marketing & Growth ────────────────────────────────────────────────────
    "skill:growth-hacking":      {"name": "Growth",             "category": "marketing", "aliases": ["growth hacking", "growth marketing", "user acquisition", "growth strategy"]},
    "skill:seo":                 {"name": "SEO",                "category": "marketing", "aliases": ["search engine optimization", "organic search", "technical seo"]},
    "skill:content-marketing":   {"name": "Content Marketing",  "category": "marketing", "aliases": ["content strategy", "content creation", "blog writing", "copywriting"]},
    "skill:performance-marketing":{"name": "Performance Marketing", "category": "marketing", "aliases": ["paid marketing", "paid ads", "google ads", "meta ads", "ppc", "sem"]},
    "skill:brand-marketing":     {"name": "Brand Marketing",   "category": "marketing", "aliases": ["brand strategy", "brand building", "brand management"]},
    "skill:email-marketing":     {"name": "Email Marketing",   "category": "marketing", "aliases": ["email campaigns", "crm marketing", "drip campaigns"]},
    "skill:marketing-analytics": {"name": "Marketing Analytics","category": "marketing", "aliases": ["marketing data", "attribution", "marketing metrics", "ga4", "google analytics"]},
    "skill:product-marketing":   {"name": "Product Marketing", "category": "marketing", "aliases": ["pmm", "product marketing manager", "messaging", "positioning"]},

    # ── Sales ─────────────────────────────────────────────────────────────────
    "skill:b2b-sales":           {"name": "B2B Sales",          "category": "sales", "aliases": ["enterprise sales", "b2b", "saas sales", "solution selling"]},
    "skill:account-management":  {"name": "Account Management", "category": "sales", "aliases": ["key account management", "customer success management", "client management"]},
    "skill:sales-strategy":      {"name": "Sales Strategy",     "category": "sales", "aliases": ["sales planning", "revenue strategy", "go-to-market sales"]},
    "skill:crm":                 {"name": "CRM",                "category": "sales", "aliases": ["salesforce", "hubspot", "customer relationship management", "zoho crm"]},
    "skill:business-development":"skill:business-development",

    # ── Leadership & Management ───────────────────────────────────────────────
    "skill:people-management":   {"name": "People Management",  "category": "leadership", "aliases": ["team management", "managing people", "direct reports", "team lead", "engineering manager"]},
    "skill:strategic-planning":  {"name": "Strategic Planning", "category": "leadership", "aliases": ["strategy", "business strategy", "long term planning", "corporate strategy"]},
    "skill:executive-communication": {"name": "Executive Communication", "category": "leadership", "aliases": ["c-suite communication", "board presentation", "executive presence", "leadership communication"]},
    "skill:hiring":              {"name": "Hiring",             "category": "leadership", "aliases": ["recruitment", "talent acquisition", "interviewing", "team building"]},
    "skill:change-management":   {"name": "Change Management",  "category": "leadership", "aliases": ["organizational change", "transformation", "change leadership"]},
    "skill:conflict-resolution": {"name": "Conflict Resolution","category": "leadership", "aliases": ["managing conflict", "difficult conversations", "mediation"]},

    # ── Finance ───────────────────────────────────────────────────────────────
    "skill:financial-modeling":  {"name": "Financial Modeling", "category": "finance", "aliases": ["excel modeling", "financial models", "dcf", "three statement model"]},
    "skill:fundraising":         {"name": "Fundraising",        "category": "finance", "aliases": ["venture capital", "investor relations", "series a", "fundraise", "pitch deck"]},
    "skill:financial-analysis":  {"name": "Financial Analysis", "category": "finance", "aliases": ["financial reporting", "budget analysis", "p&l", "variance analysis"]},

    # ── Operations ────────────────────────────────────────────────────────────
    "skill:operations-management":{"name": "Operations Management","category": "operations", "aliases": ["ops", "operations", "process management", "operational excellence"]},
    "skill:project-management":  {"name": "Project Management", "category": "operations", "aliases": ["pm", "project planning", "pmp", "project delivery", "jira", "asana"]},
    "skill:process-improvement":  {"name": "Process Improvement","category": "operations", "aliases": ["process optimization", "lean", "six sigma", "kaizen", "operational efficiency"]},
    "skill:supply-chain":         {"name": "Supply Chain",      "category": "operations", "aliases": ["supply chain management", "logistics", "procurement", "vendor management"]},

    # ── Communication & Soft skills ────────────────────────────────────────────
    "skill:public-speaking":     {"name": "Public Speaking",    "category": "communication", "aliases": ["presentations", "keynote", "conference speaking", "presenting"]},
    "skill:technical-writing":   {"name": "Technical Writing",  "category": "communication", "aliases": ["documentation", "api documentation", "technical docs", "developer docs"]},
    "skill:negotiation":         {"name": "Negotiation",        "category": "communication", "aliases": ["contract negotiation", "deal making", "negotiating"]},
}

# Build reverse lookup: alias → canonical_id
_ALIAS_INDEX: dict[str, str] = {}
for _cid, _meta in SKILL_TAXONOMY.items():
    if isinstance(_meta, dict):
        _ALIAS_INDEX[_meta["name"].lower()] = _cid
        for _alias in _meta.get("aliases", []):
            _ALIAS_INDEX[_alias.lower()] = _cid
    _ALIAS_INDEX[_cid.replace("skill:", "").replace("-", " ")] = _cid


def exact_match(raw: str) -> str | None:
    """Return canonical_id if raw string exactly matches a name or alias."""
    return _ALIAS_INDEX.get(raw.strip().lower())


def all_canonical_ids() -> list[str]:
    return list(SKILL_TAXONOMY.keys())


def skill_name(canonical_id: str) -> str:
    meta = SKILL_TAXONOMY.get(canonical_id, {})
    if isinstance(meta, dict):
        return meta.get("name", canonical_id)
    return canonical_id
