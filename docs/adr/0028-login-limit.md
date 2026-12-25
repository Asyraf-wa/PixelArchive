# 0028. Limiting wrong passwords

- Status: Accepted
- Date: 2026-12-25

## Context
The sign-in page took any number of guesses. Limits have a cost of their own: one per account lets
anyone lock the owner out, and one per address hits everybody at once when a reverse proxy makes
all visitors look the same, which is the default in Docker.

## Decision
- Three limits over ten minutes: **10** per account and address, **50** per account from
  anywhere, **100** per address over all accounts. When one is reached the answer is 429, also
  for the right password, and no password is checked.
- **A browser that signed in to the account before has its own count of 10** and is not held up
  by the others. It is recognised by a signed cookie holding the user id and a random number.
  The cookie lets nobody in, and works for that account only.
- Addresses without an account are counted the same way, so the limit does not tell which exist.
- A try is counted before the password is checked and given back when it was right, so tries sent
  at the same moment cannot slip through.
- **Counts live in memory.** The app runs as one process, and refusing stays cheap. They use the
  monotonic clock, so a computer clock that jumps does not matter.
- Reaching a limit writes one audit row with the address. What was typed is not kept when it is
  no account, since it may be a password. Each wrong try is a `login.failed` log line.
- Share links use the same counter, still 5 per link and address.

## Consequences
- An owner on a new browser may have to wait ten minutes while someone is guessing. A reset link
  (ADR 0027) gets them in.
- Restarting the app clears the counts. Running several app processes would multiply the
  limits; then the counts need to move to the database.
- Without `FORWARDED_ALLOW_IPS` behind a proxy, new browsers share the limits per address.
- API keys are not covered: they are long and random, so guessing them is hopeless.
