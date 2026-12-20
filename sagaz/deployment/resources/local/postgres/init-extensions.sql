-- Runs once on the sagaz database, when the primary's data directory is created
-- (mounted into /docker-entrypoint-initdb.d by docker-compose.yaml).
--
-- It creates no table. The sagaz storage backends create theirs, with their own schema,
-- when they initialize (CREATE TABLE IF NOT EXISTS): a table created here first would be
-- kept as it is and could break them (#939). tests/unit/deployment/
-- test_postgres_template_schema.py rejects a template that creates a sagaz table.

-- Query statistics: the server preloads the library (shared_preload_libraries).
CREATE EXTENSION IF NOT EXISTS pg_stat_statements;
