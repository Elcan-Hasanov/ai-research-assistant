-- The arXiv version whose title and abstract a row holds. NULL means unknown:
-- rows ingested before the version was kept carry no version, and no default
-- is given because any value would be a guess.
ALTER TABLE articles
    ADD COLUMN version SMALLINT;
