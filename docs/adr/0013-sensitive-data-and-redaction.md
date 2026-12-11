# 0013: Sensitive data in photos, and hiding it on the way out

Status: Accepted (2026-12-11)

## Context

Family archives hold photos of identity cards, bank cards, forms and letters. Since OCR
(Phase 3) the text in them is stored and searchable, and since MCP and exports it can leave
the server: an assistant behind MCP may be a hosted model, and an export zip is made to be
sent to someone. AGENTS.md rule 8 says OCR'd ID numbers never leave the machine, yet MCP
returned read text as it was.

## Decision

- **Detect with rules, not a model.** `services/sensitive.py` finds Malaysian IC numbers
  (YYMMDD-PB-####, with dashes, spaces or none; the date must exist in 19xx or 20xx and the
  place-of-birth code must be one the National Registration Department uses) and payment
  card numbers (13-19 digits with a valid Luhn digit). It is pure Python, so it is on for
  everyone: no download, nothing to switch on, and it only ever hides more.
- **Store the kind on the OCR line.** `ocr_blocks.sensitive` holds `my_ic`, `card` or "".
  It is set when the line is stored, like the rest of the row (rule 3: a re-run makes new
  rows); migration 0014 checks lines read before it once.
- **The owner still sees the text.** The viewer shows the line with an "IC number" badge;
  the library is theirs. The "Sensitive data" filter finds such photos, so they can be put
  in a restricted album or deleted.
- **MCP masks the digits** (`900101-14-5678` becomes `••••••-••-••••`) in `get_asset` text
  and in search reasons. The rest of the line stays, so signs and letters still help. REST
  keeps the full text and adds `sensitive` per line: it is the owner's own API (as in
  ADR 0012).
- **Exports black out lines with an ID number by default.** Such a photo goes out as a new
  JPEG (full size, upright, sRGB, no metadata) with the line covered by a solid box: a blur
  of printed digits can sometimes be read back. The manifest's `redacted` column says what
  was hidden and its checksum is of the file sent. REST can turn this off (`hide_ids`).
- **A photo of an ID or bank card is pixelated whole** in exports (about 24 blocks across):
  an ID number plus words printed on such cards ("KAD PENGENALAN", "MyKad", "WARGANEGARA",
  "VALID THRU", …). OCR misses some of a card's small print, so covering only the lines it
  read would leave names and addresses. A form or letter with a number keeps the rest.
- **Faces can be pixelated in exports** (bulk bar "Blur faces in the export", REST and MCP
  `blur_faces`), into about eight blocks across: off by default, since most exports are
  for family.
- Album sharing is between signed-in users of the same archive, so there is no public link
  to redact; exports are the only way photos leave.

## Consequences

- No new dependency. The checks cut most false hits (phone numbers, receipts, dates), but
  OCR mistakes can still miss a number: this lowers risk, it does not remove it.
- Number plates and photos of children need models (a plate detector, age estimation) and
  are left for later; they would add regions to the same export step.
- A blacked-out export is not the original: its checksum differs from the library's. The
  manifest says so per photo.
