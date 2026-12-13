# 0020: Fixity alerts

Status: Accepted (2026-12-13)

## Context

The daily fixity sweep re-reads stored files and compares their SHA-256. A failure was
written to the audit log and sent as a webhook, and the Storage page showed a count. Nobody
was told unless they had set up a webhook receiver, the count did not say which files, and
a failing file re-sent its webhook at every weekly re-check. An archive has to notice a bad
file while a good backup still exists.

## Decision

- A failing file records how it fails: **missing** (cannot be read) or **changed** (bytes
  differ). Alerts go out on a change of state only: when a file starts failing or fails
  differently, and when it passes again (`fixity.recovered`), each with an audit row and a
  webhook.
- **Email**, one per sweep (or manual check) that found a change, summing up what changed
  and how many files fail now. Sent through the organisation's own SMTP server with the
  standard library (`smtplib`), by a `mail.send` job on the io queue so a slow server never
  blocks the sweep and failures are retried; a refused login is not retried. Off until
  `mail.host` is set; recipients are `mail.to` or every active admin. Plain English text,
  marked `Auto-Submitted`, so mail filters and any client handle it.
- **Storage → Fixity** (admins) lists failing files with their storage path, so they can be
  restored from backup, and a Check again button. Admins see a banner on every page while
  any file fails.

## Consequences

- No new dependency, and nothing leaves the machine except mail to the configured server.
- If the sweep job dies after marking files but before queueing the email, that email is
  lost; the banner, the list and the webhooks still show the failure.
- Email is the first outbound channel besides webhooks; future alerts (failed jobs, disk
  space) can reuse `services.mail`.
