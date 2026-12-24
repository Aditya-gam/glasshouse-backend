"""0019 — encrypt under the random keys without key stretching.

`pgp_sym_encrypt` treats its key as a human password and hashes it tens of thousands of times per
call (`s2k-mode=3`). Ours are random 256-bit keys, which can't be guessed however fast one tries, so
the hashing bought nothing and ran twice per row: once to unwrap the DEK, once for the field. New
data uses `s2k-mode=1`, one salted pass. Never 0: that drops the salt, so every value of a user
would be encrypted under the same derived key.

This is only sound while the master key is random too. `app.db.crypto.get_master_key` refuses any
other, and the API and the worker don't start without it.

Existing data is not rewritten and stays readable: each message records the mode it was made with.
CREATE OR REPLACE keeps the owner and the grants.

Revision ID: 0019
Revises: 0018
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0019"
down_revision: str | None = "0018"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ENCRYPT_FN = """
CREATE OR REPLACE FUNCTION encrypt_field(p_user_id uuid, p_plaintext text, p_master_key text)
    RETURNS bytea LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public
AS $$
DECLARE v_dek text;
BEGIN
    SELECT pgp_sym_decrypt(wrapped_dek, p_master_key) INTO v_dek
    FROM data_keys WHERE user_id = p_user_id;
    IF v_dek IS NULL THEN
        RAISE EXCEPTION 'no data key for user %', p_user_id USING ERRCODE = 'no_data_found';
    END IF;
    RETURN pgp_sym_encrypt(p_plaintext, v_dek, 's2k-mode=1');
END;
$$
"""

_PROVISION_FN = """
CREATE OR REPLACE FUNCTION provision_user_dek(p_user_id uuid, p_master_key text)
    RETURNS void LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, public
AS $$
    INSERT INTO data_keys (user_id, wrapped_dek, kms_key_id)
    VALUES (p_user_id,
            pgp_sym_encrypt(encode(gen_random_bytes(32), 'hex'), p_master_key, 's2k-mode=1'),
            'local-mvp');
$$
"""

# As in 0001: pgcrypto's default mode. Data written in between stays readable.
_PREVIOUS_ENCRYPT_FN = _ENCRYPT_FN.replace(", 's2k-mode=1'", "")
_PREVIOUS_PROVISION_FN = _PROVISION_FN.replace(", 's2k-mode=1'", "")


def upgrade() -> None:
    op.execute(_ENCRYPT_FN)
    op.execute(_PROVISION_FN)


def downgrade() -> None:
    op.execute(_PREVIOUS_ENCRYPT_FN)
    op.execute(_PREVIOUS_PROVISION_FN)
