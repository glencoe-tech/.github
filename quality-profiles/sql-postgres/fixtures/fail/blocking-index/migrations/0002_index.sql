SET lock_timeout = '2s';
SET statement_timeout = '30s';

CREATE INDEX invoices_customer_idx ON invoices (customer_id);
