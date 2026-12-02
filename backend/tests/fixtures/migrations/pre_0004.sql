-- The public 0002 bootstrap already creates the generation column in the
-- physical position used by a fresh historical 0003 install. Preserve it
-- and set the predecessor marker without executing the current 0003 migration.
UPDATE alembic_version
SET version_num = '0003_dispatch_generation'
WHERE version_num = '0002_async_effects_deletion';
