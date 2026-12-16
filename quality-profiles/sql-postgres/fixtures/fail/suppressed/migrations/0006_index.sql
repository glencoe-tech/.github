SET lock_timeout = '2s';
SET statement_timeout = '30s';

-- squawk-ignore require-concurrent-index-creation
CREATE INDEX invoices_memo_idx ON invoices (memo);
