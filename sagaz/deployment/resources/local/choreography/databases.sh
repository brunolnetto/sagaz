#!/bin/sh
# One PostgreSQL database per service of ./services, for the templates that keep the
# saga logs in PostgreSQL (../choreography_kafka and its siblings mount it into
# /docker-entrypoint-initdb.d). Each service's SAGA_LOG_URL names its own database: the
# services share no log. Runs once, when the data volume is created.
set -e
for database in orders inventory payments tracker; do
  psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname postgres \
    -c "CREATE DATABASE $database"
done
