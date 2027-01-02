-- OAuth access and refresh tokens are stored as their sha256 hex from now on,
-- so a copy of the table signs nobody in. Rows written before this hold the
-- token itself (a uuid): hash them in place. A stored hash is 64 lowercase hex
-- characters and a uuid never is, so a row already hashed is left alone and the
-- file is safe to run twice.
update public.oauth_tokens
set token = encode(sha256(convert_to(token, 'UTF8')), 'hex')
where token !~ '^[0-9a-f]{64}$';

update public.refresh_tokens
set token = encode(sha256(convert_to(token, 'UTF8')), 'hex')
where token !~ '^[0-9a-f]{64}$';

-- Access tokens now live an hour and refresh tokens 30 days: cut the year-long
-- ones already issued down to that. Agents refresh as they would at expiry.
update public.oauth_tokens
set expires_at = now() + interval '1 hour'
where expires_at > now() + interval '1 hour';

update public.refresh_tokens
set expires_at = now() + interval '30 days'
where expires_at > now() + interval '30 days';
