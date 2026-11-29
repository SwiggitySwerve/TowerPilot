# Vendored frontend libraries

Preact major chosen: **11** (11.2.0). The npm registry publishes a stable, non-prerelease 11.x
(`dist-tags.latest` is 11.2.0; the beta and rc tags are separate), so the rule "use stable 11.x when it
exists, otherwise the latest stable 10.x" selects 11. The API used here (h, render, hooks, signals, htm)
is the same in 10 and 11, and `@preact/signals` declares `preact >= 10.25.0 || >=11.0.0-0` as its peer range.

There is no Node, package.json, lockfile or build step. Each file below is the published ES module build,
copied byte for byte from the registry tarball and saved with a `.js` extension. Bare specifiers inside the
files (`preact`, `preact/hooks`, `@preact/signals-core`) are left untouched and resolved by `importmap.json`.
Nothing is loaded from a CDN at runtime. Licences are in `LICENSE-<name>.txt`.

| File | Package | Version | Tarball URL | Path in tarball | SHA-256 |
| --- | --- | --- | --- | --- | --- |
| preact.js | preact | 11.2.0 | https://registry.npmjs.org/preact/-/preact-11.2.0.tgz | package/dist/preact.mjs | bdcbd9abdf2c77c5c45326eab42191e949222d479d0d5f69467387a77040cb55 |
| preact-hooks.js | preact/hooks | 11.2.0 | https://registry.npmjs.org/preact/-/preact-11.2.0.tgz | package/hooks/dist/hooks.mjs | e862ab2973aa6455eaa0f77c5d832d2157d6be59a17c8ba546550a575b58c6b4 |
| signals-core.js | @preact/signals-core | 1.14.5 | https://registry.npmjs.org/@preact/signals-core/-/signals-core-1.14.5.tgz | package/dist/signals-core.mjs | 0c80bc127d72ecb1496ef116ffddae75079829a3af01e7f417c8e5a6474c68b6 |
| signals.js | @preact/signals | 2.11.4 | https://registry.npmjs.org/@preact/signals/-/signals-2.11.4.tgz | package/dist/signals.mjs | ba8177597f45acaca4d05dcf3966b527d0a8264cfa2b0a87ace92dff324217f8 |
| htm.js | htm | 3.1.1 | https://registry.npmjs.org/htm/-/htm-3.1.1.tgz | package/dist/htm.mjs | ab33dd3f38059b9be4d5f5350128eefb2356639c4e0bbe9d9e8b3ba75847e9e4 |

## How to upgrade

1. Download the new tarball from the URL pattern above, extract the listed path, and overwrite the vendored file.
2. Update the version, tarball URL and SHA-256 in the table (`sha256sum <file>`), and replace the licence file if it changed.
3. Run `python -m pytest tests/test_static_vendor.py` and `python -m pytest -m ui tests/ui/test_vendor_boot.py`.
