-- The paid fact check on a finished nonfiction book: its status, the sentences
-- it flagged and what the author decided about each.
alter table books add column if not exists factcheck jsonb;
