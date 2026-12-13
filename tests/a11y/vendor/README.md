# Vendored test tools

- `axe.min.js`: [axe-core](https://github.com/dequelabs/axe-core) 4.14.1 by Deque Systems,
  MPL-2.0 (`axe-LICENSE.txt`), copied unchanged from the npm package
  `axe-core-4.14.1.tgz` (sha512 checked against the registry). Used only by
  `tests/a11y`; never shipped in the app or the Docker runtime image.

To update: download the new tarball from `https://registry.npmjs.org/axe-core/-/axe-core-X.Y.Z.tgz`,
check its `dist.integrity`, copy `package/axe.min.js` and `package/LICENSE` here.
