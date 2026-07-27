CREATE TABLE IF NOT EXISTS auth_accounts (
    provider TEXT NOT NULL,
    provider_subject TEXT NOT NULL,
    person_id TEXT NOT NULL UNIQUE,
    email TEXT NOT NULL,
    display_name TEXT NOT NULL,
    picture_url TEXT,
    hosted_domain TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_login_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (provider, provider_subject)
);

CREATE INDEX IF NOT EXISTS auth_accounts_email_idx
    ON auth_accounts (email);
