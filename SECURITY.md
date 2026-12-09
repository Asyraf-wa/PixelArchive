# Security Policy

PixelArchive stores organisations' photos, personal data and, with the face module, biometric data. We take reports seriously.

## Reporting

Please **do not open a public issue** for a vulnerability. Use GitHub's private vulnerability reporting ("Security" tab → "Report a vulnerability") on this repository. We aim to reply within 7 days and to fix confirmed high-severity issues within 30 days.

## Supported versions

Pre-alpha: only the latest `main` gets fixes.

## Scope notes

- Uploaded images are untrusted input; decoding bugs, decompression bombs and metadata parsing issues are in scope.
- External AI providers are opt-in; data sent to them is governed by their terms.
