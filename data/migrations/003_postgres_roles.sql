\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '30s';

DO $roles$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'market_owner') THEN
        CREATE ROLE market_owner NOLOGIN;
    END IF;
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'market_migrator') THEN
        CREATE ROLE market_migrator LOGIN NOINHERIT;
    END IF;
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'market_backup') THEN
        CREATE ROLE market_backup LOGIN;
    END IF;
END
$roles$;

GRANT market_owner TO market_migrator WITH INHERIT FALSE, SET TRUE;
ALTER DATABASE :"DBNAME" OWNER TO market_owner;
REVOKE ALL ON DATABASE :"DBNAME" FROM PUBLIC, market, market_migrator, market_backup;
GRANT CONNECT ON DATABASE :"DBNAME" TO market, market_migrator, market_backup;
-- The historical K-line tool uses transaction-scoped staging tables.
GRANT TEMPORARY ON DATABASE :"DBNAME" TO market;

REVOKE ALL ON SCHEMA public FROM PUBLIC, market, market_migrator, market_backup;
GRANT USAGE ON SCHEMA public TO market, market_backup;

-- Transfer only objects in this database and schema. Table-owned sequences follow their tables.
SELECT format('ALTER %s %I.%I OWNER TO market_owner;',
    CASE c.relkind WHEN 'S' THEN 'SEQUENCE' ELSE 'TABLE' END, n.nspname, c.relname)
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p', 'S')
  AND c.relowner = 'market'::regrole
  AND NOT (c.relkind = 'S' AND EXISTS (
      SELECT FROM pg_depend d
      WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid
        AND d.refclassid = 'pg_class'::regclass AND d.deptype IN ('a', 'i')
  ))
ORDER BY c.relkind = 'S', c.relname
\gexec

REVOKE ALL ON ALL TABLES IN SCHEMA public FROM PUBLIC, market_migrator, market_backup;
REVOKE TRUNCATE, REFERENCES, TRIGGER ON ALL TABLES IN SCHEMA public FROM market;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM PUBLIC, market_migrator, market_backup;
REVOKE SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA public FROM market;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO market, market_backup;
GRANT SELECT ON ALL SEQUENCES IN SCHEMA public TO market_backup;

ALTER DEFAULT PRIVILEGES FOR ROLE market_owner IN SCHEMA public
    GRANT SELECT ON TABLES TO market_backup;
ALTER DEFAULT PRIVILEGES FOR ROLE market_owner IN SCHEMA public
    GRANT SELECT ON SEQUENCES TO market_backup;
ALTER DEFAULT PRIVILEGES FOR ROLE market_owner IN SCHEMA public
    GRANT SELECT ON TABLES TO market;
ALTER DEFAULT PRIVILEGES FOR ROLE market_owner IN SCHEMA public
    GRANT USAGE ON SEQUENCES TO market;

COMMIT;
