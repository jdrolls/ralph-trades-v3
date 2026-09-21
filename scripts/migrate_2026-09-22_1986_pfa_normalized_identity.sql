-- #1986 Forward-only normalized prop-farm identity.
-- Apply with the normal migration runner. This intentionally aborts before
-- creating the index if historical nonblank identity data is ambiguous; repair
-- those rows explicitly, then rerun. Blank names remain outside the identity
-- because legacy historical rows may not have a Copier account name.
DO $$
DECLARE
    duplicate_identity TEXT;
BEGIN
    SELECT format('%s / %s', lower(trim(firm)), lower(trim(account_name)))
      INTO duplicate_identity
      FROM prop_farm_accounts
     WHERE nullif(trim(firm), '') IS NOT NULL
       AND nullif(trim(account_name), '') IS NOT NULL
     GROUP BY lower(trim(firm)), lower(trim(account_name))
    HAVING count(*) > 1
     LIMIT 1;
    IF duplicate_identity IS NOT NULL THEN
        RAISE EXCEPTION '#1986 cannot create normalized prop-farm identity index: duplicate %', duplicate_identity
            USING HINT = 'Resolve duplicate nonblank (lower(trim(firm)), lower(trim(account_name))) rows, then rerun this migration.';
    END IF;
END $$;

CREATE UNIQUE INDEX IF NOT EXISTS uq_prop_farm_accounts_normalized_identity
    ON prop_farm_accounts (lower(trim(firm)), lower(trim(account_name)))
    WHERE nullif(trim(firm), '') IS NOT NULL
      AND nullif(trim(account_name), '') IS NOT NULL;

COMMENT ON INDEX uq_prop_farm_accounts_normalized_identity IS
    '#1986: one nonblank normalized firm/account Copier identity; migration fails loudly on historical duplicates.';
