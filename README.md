# Ladybird fingerprint-resistance patches

Two source patch sets for [Ladybird](https://github.com/LadybirdBrowser/ladybird) `2026.52.1`
(base revision `20fa4e74ebbca7b0db7c9ecd9ccc37f28756c649`), plus a combined patch and an A/B/C
comparison script that measures what a website can still observe.

These are independent patches against upstream Ladybird. They are **not** merged upstream and
are not affiliated with the Ladybird project. Ladybird is BSD-2-Clause licensed; see `LICENSE`.

## What is in here

| Patch | Files | What it does |
| --- | --- | --- |
| `hide-webgl-gpu-strings.patch` | 5 | Always-on removal of `WEBGL_debug_renderer_info` |
| `tier-a-anti-fingerprinting.patch` | 31 | Opt-in **Anti-fingerprinting** setting (identity normalization) |
| `ladybird-fingerprint-resistance-combined.patch` | 36 | Both of the above in one patch against pristine upstream |

The two patch sets touch **disjoint** file sets, so they can be applied stacked or combined:

```bash
git apply -p1 hide-webgl-gpu-strings.patch
git apply -p1 tier-a-anti-fingerprinting.patch
# or, equivalently:
git apply -p1 ladybird-fingerprint-resistance-combined.patch
```

(`patch -p1 < file.patch` works just as well as `git apply -p1`.)

### 1. WebGL GPU string hiding (always on)

- `WEBGL_debug_renderer_info` is unregistered: `getExtension("WEBGL_debug_renderer_info")`
  returns `null` and the extension is omitted from `getSupportedExtensions()`.
- The raw `0x9245` / `0x9246` constants (`UNMASKED_VENDOR_WEBGL`, `UNMASKED_RENDERER_WEBGL`)
  return `null` and raise `INVALID_ENUM`.
- Normal WebGL still works; `gl.RENDERER` reports the generic `"Mozilla WebGL"`.
- Verified: `*webgl*` text tests 33/0 and `*navigator-compatibility*` 3/0.

### 2. Tier A anti-fingerprinting (opt-in)

Enabled by `"antiFingerprinting": true` in `Settings.json` or the **Anti-fingerprinting
protection** checkbox in `about:settings` → Privacy. The setting propagates live to all open
pages, out-of-process iframes and workers, without a browser restart.

While enabled, every realm and every request reports one frozen, uniform identity:

- `navigator.userAgent` and the HTTP `User-Agent` header (navigation, subresources, page and
  worker `fetch`, worker scripts, cross-site iframes) —
  `Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36`
- `navigator.platform` = `MacIntel`; compatibility mode = Chrome (`productSub` `20030107`)
- `navigator.hardwareConcurrency` = `min(real, 4)` (never 0 — 1 is reported if the host reports 0)
- time zone `UTC` (`Intl` resolves `"UTC"`, offsets 0)
- languages `["en-US", "en"]` and `Accept-Language: en-US,en`
- `screen.width` / `screen.height` floored to 200 CSS-px buckets, **without** changing the
  layout viewport (`innerWidth` / `innerHeight` stay as they are)

Turning the setting off restores the previous configuration. With the setting off or absent,
behaviour is unchanged from upstream, except that `Settings.json` now serializes
`"antiFingerprinting": false`.

## Applying the patches

```bash
git clone https://github.com/LadybirdBrowser/ladybird.git
cd ladybird
git checkout 20fa4e74ebbca7b0db7c9ecd9ccc37f28756c649   # 2026.52.1 base revision

# Option 1 — combined patch
git apply /path/to/ladybird-fingerprint-resistance-combined.patch

# Option 2 — stack WebGL first, then Tier A (disjoint file sets)
git apply /path/to/hide-webgl-gpu-strings.patch
git apply /path/to/tier-a-anti-fingerprinting.patch
```

If you already have a checkout at another revision, `git apply --check -p1 <patch>` tells you
whether the hunks still line up.

## Building and running

Build Ladybird as usual — see upstream `Documentation/` and `Meta/ladybird.py build` (a plain
`ninja -C Build/release ladybird` or `./Meta/ladybird.py run` works once the tree is configured).

The Tier A patch registers three Python integration tests plus one C++ test case in
`Tests/LibWebView/CMakeLists.txt`:

- `TestLibWebView` (CTest) — includes `TestAntiFingerprintingSettings.cpp`; filter with
  `ctest --test-dir Build/release -R anti-fingerprinting`
- `test-anti-fingerprinting-behaviours.py` — page / iframe / worker identity coherence
- `test-anti-fingerprinting-http-ua.py` — HTTP `User-Agent` and `Accept-Language` on navigation,
  subresources, `fetch` and worker scripts
- `test-anti-fingerprinting-settings.py` — Settings.json persistence and the WebDriver surface

They can also be run directly against a built binary:

```bash
python3 Tests/LibWebView/test-anti-fingerprinting-behaviours.py Build/release/bin/ladybird
python3 Tests/LibWebView/test-anti-fingerprinting-http-ua.py Build/release/bin/ladybird
python3 Tests/LibWebView/test-anti-fingerprinting-settings.py Build/release/bin/WebDriver
```

## Measuring it: `compare-fingerprints.py`

A stdlib-only script that runs five profiles headlessly with isolated `--profile-path`, `HOME`
and `XDG_*` directories (under `/tmp/opencode/fp-compare`), reads observables through DevTools
and a local HTTP server, and prints a markdown table plus PASS/FAIL assertions:

| Run | Binary | Configuration |
| --- | --- | --- |
| A | stock | upstream defaults |
| B1 | patched | Tier A off |
| B2 | patched | Tier A off + Firefox user-agent preset + `fr-FR` languages |
| C1 | patched | Tier A on, clean profile |
| C2 | patched | Tier A on + conflicting preset / languages / time zone |

The point of C1 vs C2 is that the conflicting preset must not leak: with Tier A on, both runs
produce the **same** identity hash, while the stock run still exposes the raw GPU strings,
`hardwareConcurrency: 12` and `Europe/Berlin`.

```bash
python3 compare-fingerprints.py \
    --patched /path/to/patched-ladybird-or-AppImage \
    --stock   /path/to/stock-ladybird
# or set LADYBIRD_PATCHED / LADYBIRD_STOCK
```

Defaults: `--patched` falls back to `dist/ladybird-2026.52.1-fp-patch-Linux-x86_64.AppImage`,
then `./ladybird/Build/release/bin/ladybird`, then `ladybird` on `PATH`; `--stock` falls back to
`~/.local/bin/ladybird`; `--harness` defaults to
`./ladybird/Tests/LibWebView/test-anti-fingerprinting-behaviours.py`, so clone Ladybird into
`./ladybird` or pass `--harness`. It never touches your real `~/.config/Ladybird` profile.

### Manual two-instance check

```bash
./ladybird-2026.52.1-fp-patch-Linux-x86_64.AppImage --profile-path=/tmp/lb-off --devtools=6101 &
./ladybird-2026.52.1-fp-patch-Linux-x86_64.AppImage --profile-path=/tmp/lb-on  --devtools=6102 &
# then write {"antiFingerprinting": true} into /tmp/lb-on/config/Settings.json
# (or tick about:settings -> Privacy -> Anti-fingerprinting protection)
```

`Settings.json` lives at `<profile-path>/config/Settings.json`. Example:

```json
{
  "antiFingerprinting": true
}
```

## Prebuilt AppImage

The [Releases page](https://github.com/seszele64/ladybird-fingerprint-resistance/releases) has
`ladybird-2026.52.1-fp-patch-Linux-x86_64.AppImage` (v0.1.0), built from this patch set:

```bash
chmod +x ladybird-2026.52.1-fp-patch-Linux-x86_64.AppImage
./ladybird-2026.52.1-fp-patch-Linux-x86_64.AppImage --profile-path=/tmp/lb-on
```

SHA-256: `032941c6a29038759db569629c13112b82093be56fdba081e8bc19531921f7fc`

It is an **unsigned local build** — Linux x86_64, linked against Arch / system Qt 6.12.1, so it
may not start on older distributions or other Qt versions. If it does not, build from source
with the patches above.

## Verification evidence

- 1089 `TestLibWebView` tests pass with Tier A applied.
- 11 browser-behaviour cases, 2 HTTP `User-Agent` cases, 2 WebDriver settings cases and 7 C++
  settings cases pass; `test-web` filters for `*webgl*` (33/0) and
  `*navigator-compatibility*` (3/0) pass.
- `compare-fingerprints.py`: 26/26 assertions pass, C1 and C2 hash identically, and the stock
  run exposes the real GPU, CPU count and time zone.
- With Tier A on, the conflicting Firefox-preset / `fr-FR` / `America/New_York` profile
  converges to the same fingerprint as the clean profile, across page, iframe, worker and HTTP
  headers.

## Scope and limitations

These patches do **not** normalize or farble:

- Canvas 2D readback, WebGL `readPixels`, audio (AudioContext / fingerprinting), and font
  enumeration
- `navigator.deviceMemory`
- TLS (JA3/JA4), HTTP/2 settings and other network-level fingerprints
- WebGL capability limits (`MAX_TEXTURE_SIZE`, supported extension set, ...) — only the debug
  renderer strings and the extension itself are hidden
- Screen size is **bucketed to 200 px**, not fixed, and `innerWidth` / `innerHeight` still
  reflect the real window

Also note that the Tier A identity is deliberately a frozen, shared Chrome-on-macOS profile: it
makes you look like everyone else using it, not like nobody.

## `CONTRACT.md`

`CONTRACT.md` is the binding specification that Tier A was implemented and reviewed against
(TDD contract: settings surface, realm coherence, HTTP header propagation, persistence and
negative cases). It documents intent and edge cases the patches are expected to honour.

## License

BSD-2-Clause, following upstream Ladybird. See `LICENSE`.