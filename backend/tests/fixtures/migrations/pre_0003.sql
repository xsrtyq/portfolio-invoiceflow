-- Reconstruct the installed 0002 queue layout after the public 0002 bootstrap.
-- The current metadata-based bootstrap already contains this later column.
ALTER TABLE queue_publication DROP COLUMN reserved_attempt_no;
