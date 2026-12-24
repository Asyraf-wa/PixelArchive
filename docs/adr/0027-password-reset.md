# 0027. Password reset links

- Status: Accepted
- Date: 2026-12-24

## Context
Someone who forgot their password needed a person with a shell on the server
(`pixelarchive users passwd`), who then also knew the new password.

## Decision
- **A signed link, nothing stored.** It holds the user id, an expiry and an HMAC with
  `secret_key` over the current password hash and session key (ADR 0024). Choosing a password
  replaces both, so the link works once, and every other open link and session ends with it.
  "Sign out", deactivating the account or changing `secret_key` also cancel a link.
- **From an admin**, on the Users page, for 24 hours. Works without email. The link is shown
  once, in the page itself, and making it is audited.
- **By email**, from the sign-in page, for one hour. Only with `mail.host` **and**
  `mail.link_base`: the form is public, and its `Host` header must not decide where the link in
  the email points. Without them the page says to ask an admin.
- **The page does not tell who has an account.** The answer is the same for every address, and
  the lookup happens in the job, so the time it takes is the same too.
- One email per address in ten minutes, and 60 requests an hour in all.

## Consequences
- An admin can enter any account through such a link. They could already on the server; now it
  is in the audit log, and the owner notices, because their password no longer works.
- Someone can use up the 60 requests an hour. Admin links keep working then.
- The job queue holds the address typed, never a working link.
