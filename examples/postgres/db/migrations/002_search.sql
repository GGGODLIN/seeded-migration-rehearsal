CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE EXTENSION IF NOT EXISTS pgcrypto;
CREATE EXTENSION IF NOT EXISTS citext;
CREATE EXTENSION IF NOT EXISTS "uuid-ossp";
ALTER TABLE customers ADD COLUMN embedding vector(3);
CREATE INDEX customers_email_trgm ON customers USING gin (email gin_trgm_ops);
