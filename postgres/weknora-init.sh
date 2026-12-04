#!/bin/bash
# Run by the weknora-db-init service on every start (compose.yaml). Creates WeKnora's own
# database and login in the shared Postgres if they are missing, and the extensions WeKnora
# needs, which only the postgres superuser may create. Changes nothing once they exist,
# apart from keeping the login's password in step with WEKNORA_DB_PASSWORD in .env.
# WeKnora's login can reach its own database and nothing else.
set -euo pipefail

if [[ -z "${WEKNORA_DB_PASSWORD:-}" ]]; then
	echo "WEKNORA_DB_PASSWORD is empty. Run server/update.sh, which fills it in .env." >&2
	exit 1
fi

psql -v ON_ERROR_STOP=1 -d postgres -v pw="$WEKNORA_DB_PASSWORD" <<-'SQL'
	SELECT 'CREATE ROLE weknora LOGIN'
	WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'weknora') \gexec
	ALTER ROLE weknora LOGIN PASSWORD :'pw';
	SELECT 'CREATE DATABASE weknora OWNER weknora'
	WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'weknora') \gexec
	REVOKE ALL ON DATABASE weknora FROM PUBLIC;
	GRANT CONNECT, TEMPORARY ON DATABASE weknora TO weknora;
	SQL

psql -v ON_ERROR_STOP=1 -d weknora <<-'SQL'
	ALTER SCHEMA public OWNER TO weknora;
	CREATE EXTENSION IF NOT EXISTS "uuid-ossp";
	CREATE EXTENSION IF NOT EXISTS vector;
	CREATE EXTENSION IF NOT EXISTS pg_trgm;
	CREATE EXTENSION IF NOT EXISTS pg_search;
	-- WeKnora's set-up steps run "ALTER EXTENSION pg_search UPDATE", which only the
	-- extension's owner may run, so its login owns the extensions in its own database.
	-- PostgreSQL has no command for this, hence the direct change. The update changes
	-- nothing here: the extensions are created at the version this image ships.
	UPDATE pg_extension SET extowner = 'weknora'::regrole
	WHERE extname IN ('uuid-ossp', 'vector', 'pg_trgm', 'pg_search');
	SQL

# The pipelines may read one table of WeKnora's: task_dead_letters, its record of work it gave
# up on, so that no wiki build counts as finished with work missing (f/dhr/O2/completeness.py,
# 4 Dec 2026). Read only, and nothing else of WeKnora's. The pipeline login switches to the
# "team" role on connecting (postgres/20-project.sh), so the grants go to team. WeKnora makes
# the table when it first starts, after this has run: on a new server the grant is added at
# the next start (server/update.sh).
psql -v ON_ERROR_STOP=1 -d postgres <<-'SQL'
	SELECT 'GRANT CONNECT ON DATABASE weknora TO team'
	WHERE EXISTS (SELECT FROM pg_roles WHERE rolname = 'team') \gexec
	SQL
psql -v ON_ERROR_STOP=1 -d weknora <<-'SQL'
	DO $$
	BEGIN
	    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'team') THEN
	        GRANT USAGE ON SCHEMA public TO team;
	        IF to_regclass('public.task_dead_letters') IS NOT NULL THEN
	            GRANT SELECT ON public.task_dead_letters TO team;
	        END IF;
	    END IF;
	END $$;
	SQL

echo "WeKnora database ready."
