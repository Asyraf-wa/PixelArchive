#!/bin/sh
# Runs once when the database volume is first created: pgvector + a separate test database.
set -e
psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" <<SQL
CREATE EXTENSION IF NOT EXISTS vector;
CREATE DATABASE "${POSTGRES_DB}_test";
SQL
psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "${POSTGRES_DB}_test" -c "CREATE EXTENSION IF NOT EXISTS vector;"
