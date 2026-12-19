-- When the employer published a discovered posting, as its job board states it. NULL when unknown.
-- Distinct from created_at (when this organization stored it), so freshness is never guessed.
ALTER TABLE job_postings ADD COLUMN posted_at timestamptz;
CREATE INDEX job_postings_url_idx ON job_postings (org_id, url) WHERE url IS NOT NULL;
