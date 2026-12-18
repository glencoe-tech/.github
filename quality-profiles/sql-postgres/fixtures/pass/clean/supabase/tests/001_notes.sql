-- A pgTAP test as psql runs it: meta-commands, variables and its own transaction.
\set ON_ERROR_STOP on
\set owner '''aaaaaaaa-0000-0000-0000-000000000000'''
BEGIN;
SELECT plan(1);
SELECT set_config('request.jwt.claims', :'claims', true);
SELECT quote_literal(count(*)) AS notes FROM notes WHERE owner_id = :owner::uuid
\gset
SELECT is(:notes::int, 0, 'a new owner has no notes');
SELECT * FROM finish();
ROLLBACK;
