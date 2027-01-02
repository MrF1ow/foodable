-- The access token a refresh token was issued beside (its sha256 hex, as
-- oauth_tokens.token stores it), so spending the refresh token ends that access
-- token too. Additive only: nullable, and a refresh token issued before this has
-- none (its access token runs out on its own expiry).
alter table public.refresh_tokens
    add column if not exists access_token text;
