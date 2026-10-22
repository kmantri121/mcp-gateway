#!/bin/sh
# Runs once, when PostgreSQL first creates an empty data volume.
# Creates the gateway's login. Its password comes from .env, so it never appears in git.
# What it may do is granted in the migrations, next to each table.
set -eu
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
     -v gateway_password="$GATEWAY_DB_PASSWORD" <<'SQL'
CREATE ROLE gateway LOGIN PASSWORD :'gateway_password';
SQL
