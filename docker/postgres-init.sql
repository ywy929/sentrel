-- Runs once on first start of an empty data volume.
CREATE ROLE sentrel_owner LOGIN PASSWORD 'sentrel_owner' NOSUPERUSER NOBYPASSRLS;
CREATE ROLE sentrel_app LOGIN PASSWORD 'sentrel_app' NOSUPERUSER NOBYPASSRLS;
CREATE DATABASE sentrel OWNER sentrel_owner;
\connect sentrel
GRANT CONNECT ON DATABASE sentrel TO sentrel_app;
GRANT USAGE ON SCHEMA public TO sentrel_app;
