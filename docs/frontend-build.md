# Frontend Build

Product pages extend `templates/product_base.html` and load the shared
`partials/tailwind_brand.html` partial. Serve scripts, styles and fonts from
this origin. Never load the Tailwind CDN. Deployments can enable GA4 and Matomo
as external scripts.

Tailwind CSS and its separate CLI are both pinned to 4.3.3. The CLI reads
`static/css/tailwind.css` and writes the tracked, compiled
`static/css/openleg.css`. Theme tokens live in the source CSS. Explicit source
paths scan `templates/` and `static/js/`; tests and documentation are excluded.
Install the pinned dependencies and rebuild it with:

```bash
npm ci
npm run build:css
```

Commit `static/css/openleg.css` whenever source utilities change. CI rebuilds the
stylesheet and rejects a differing generated file.

The opt-in complete redesign additionally loads `static/css/site_release.css`.
Its semantic overrides and shared components follow [design.md](../design.md).
They apply only when `SITE_RELEASE_ENABLED` is true. Rebuild Tailwind after
changing templates that introduce utility classes, even when the shared theme
itself uses plain CSS.

Tailwind v4 requires Safari 16.4+, Chrome 111+ or Firefox 128+. See the
[upstream upgrade guide](https://tailwindcss.com/docs/upgrade-guide).

## Vendored assets

These files ship under `static/vendor/`. They are copied from exact npm
releases and do not require npm packages in the runtime image or a CSS rebuild.
To refresh a dependency, run `npm pack --ignore-scripts` with the pinned package
and version below. Extract the listed tarball members into the corresponding
versioned directory, stripping the source path prefixes and keeping Leaflet's
`images/` directory alongside its stylesheet. Use the file names below so
the Docker build includes both Chart.js notices. Compare each copied file with
the matching tarball member and update `static/vendor/SHA256SUMS`. Run
`sha256sum -c SHA256SUMS` from `static/vendor/` to verify the saved hashes.

| npm package | Tarball members | Destination |
| --- | --- | --- |
| `leaflet@1.9.4` | `package/dist/leaflet.js`, `package/dist/leaflet.css`, `package/dist/images/*.png`, `package/LICENSE` | `static/vendor/leaflet-1.9.4/` |
| `chart.js@4.6.2` | `package/dist/chart.umd.min.js`, `package/LICENSE.md` as `LICENSE` | `static/vendor/chart.js-4.6.2/` |
| `@kurkle/color@0.6.6` | `package/LICENSE` as `LICENSE-kurkle-color` | `static/vendor/chart.js-4.6.2/` |
| `@fontsource/jetbrains-mono@5.3.0` | `package/files/jetbrains-mono-latin-{400,500,700}-normal.woff2`, `package/LICENSE` | `static/vendor/jetbrains-mono-5.3.0/` |

The Chart.js UMD bundle includes `@kurkle/color@0.6.6`. Its license has
SHA-256 `89ba0032731489153d552db918b727feb05128cf9eca20092875a9ad14147671`.
Check the bundled Color version and update its notice when refreshing Chart.js.

When changing a version, update the matching references in the templates,
`static/css/jetbrains-mono.css`, `static/images/openleg-logo.svg` and the tests.
