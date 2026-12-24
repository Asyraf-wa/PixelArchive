# 0024. Ending sessions, and invitations

- Status: Accepted
- Date: 2026-12-24

## Context
The session is a signed cookie with the user id, so the server could not end one: after a
password change, whoever had a stolen cookie stayed signed in until it expired. New accounts
needed an admin to invent a first password and pass it on.

## Decision
**Sessions.** Each user has a random `session_key`, copied into the cookie at sign-in and
compared on every request. Replacing it ends all of that user's sessions. This happens when the
password changes, when an account is (de)activated, and on request. A random key rather than a
counter, so knowing a user id and `secret_key` is not enough to forge a cookie. No session
table: a list of devices would mean storing addresses and browsers, for little gain here.

API keys are not sessions: they are listed and revoked one by one and are left alone.

**Invitations.** A row holds the address, role, expiry (7 days) and a random nonce. The link is
the row's id plus an HMAC of id and nonce with `secret_key`. Neither a leaked database nor the
job queue (which holds the email until it is sent) contains a working link, yet an admin can
copy it again. Accepting or withdrawing deletes the row; the audit log keeps the history. The
address and role always come from the row. An invitation stops working when the admin who sent
it is no longer an active admin.

## Consequences
- Everyone signs in once more after migration 0020.
- "Sign out" in one browser clears only that browser's cookie. A copy of the cookie works until
  it expires or the key is replaced.
- Changing `secret_key` ends all sessions and open invitations.
- The link in an email uses `mail.link_base`, or else the address the admin was using.
