# Releasing

A pushed tag `vX.Y.Z` runs `.github/workflows/release.yml`. It builds the package and the
runtime image, starts the install stack (`deploy/docker-compose.yml`) with that image, and only
then pushes the image to `ghcr.io/asyraf-wa/pixelarchive` as `X.Y.Z`, `X.Y` and `latest`. The
package goes to PyPI only when that is switched on (below). Images are built for x86-64 only.

## Every release

1. In `CHANGELOG.md`, rename `[Unreleased]` to the version and date, and add its link.
2. Set `version` in `pyproject.toml` and run `uv lock`.
3. Commit as `chore: vX.Y.Z`, wait for CI on `main` to pass, then tag that commit and push the tag.

The workflow stops if the tag and the package version differ.

## The image is public

The container package `pixelarchive` was public from its first release (v0.17.0), so the README's
quick start works for everyone. If a pull ever fails with "denied", check your profile →
Packages → `pixelarchive` → Package settings → Change visibility.

## Once: PyPI

1. Create a [PyPI](https://pypi.org/) account with two-factor authentication.
2. Under Publishing, add a pending trusted publisher: project `pixelarchive`, owner
   `Asyraf-wa`, repository `PixelArchive`, workflow `release.yml`, environment `pypi`.
3. On GitHub, under Settings → Environments, create `pypi`. Adding yourself as a required
   reviewer makes every upload wait for your approval.
4. Under Settings → Secrets and variables → Actions → Variables, add `PUBLISH_PYPI` = `true`.
5. After the first upload, change the README's `pip install` line to `pip install "pixelarchive[ai]"`.

No API token is stored anywhere. A version on PyPI can never be uploaded twice, even if deleted.
