-- CONVERSION TRANSPARENCY provenance (feature 15, 2026-12-03):
-- ex_chain_deposits and ex_payouts already store amount_raw and
-- usd_rate (migration 20261023000100), but wallet-service/src/prices.mjs
-- discards WHICH source priced a conversion (Coinbase spot, Kraken
-- fallback, or the fixed 1-to-1 stablecoin rate). This adds the missing
-- provenance column to both money tables. Nullable with no default:
-- rows written before this migration honestly read as source unknown
-- (the API surfaces them as rate_source = null), and the wallet service
-- stamps every new credit / payout broadcast from the same change set
-- (scripts/apply_conversion_transparency.py). No money moves here.
alter table public.ex_chain_deposits add column if not exists rate_source text;
alter table public.ex_payouts add column if not exists rate_source text;

notify pgrst, 'reload schema';
