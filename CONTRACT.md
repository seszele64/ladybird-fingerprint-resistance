# Contract: Tier A Anti-Fingerprinting Mode

## Promise

Ladybird 2026.52.1 gains one opt-in, browser-wide setting, `antiFingerprinting` (default `false`). When enabled, all web content in the session — top-level pages, cross-site/out-of-process iframes, tabs, and dedicated workers — observes one stable, coherent Tier A identity: a capped `hardwareConcurrency`, Chrome-on-macOS UA/platform/compatibility-mode identity, UTC time, pinned English languages and `Accept-Language`, and screen dimensions floored to multiples of 200 CSS px. The values never vary by origin, URL, tab, frame, process, or worker, and pages cannot opt out.

When disabled or absent, all five surfaces behave exactly as before. Toggling through `about:settings` applies live and persists; disabling restores the previously configured values. Direct edits to `Settings.json` while the browser runs take effect only after restart. The separately implemented WebGL GPU-string/debug-extension patch remains active regardless of this setting and is not changed by it.

## Interface

### Persisted setting

- File: `<profile>/config/Settings.json`, where `<profile>` is the directory passed to `--profile-path`.
- Key: top-level boolean `"antiFingerprinting"`; default `false`. Serialization always emits the key as a JSON boolean, including `false`.
- C++ surface: `WebView::Settings::anti_fingerprinting()`, `set_anti_fingerprinting(bool)`, observer callback `anti_fingerprinting_changed()`, handled through existing `load_from_json()`, `serialize_json()`, and `replace_with_json()` / change-diff plumbing. Exact declarations, matching the neighbouring settings in `Libraries/LibWebView/Settings.h`:
  - `bool anti_fingerprinting() const;` — same shape as `bool restore_previous_session() const` (`Settings.h:333`) and `bool background_networking_enabled() const` (`Settings.h:407`); it must be callable on a `Settings const&` (the frozen C++ test reads it through a `Settings const&` in its `serialize_json()` helper).
  - `void set_anti_fingerprinting(bool);` — same shape as `void set_restore_previous_session(bool);` (`Settings.h:334`); like its siblings it persists the settings file (`persist_settings()`), which is what the round-trip test relies on when it re-creates settings from the same path.
  - Observer callback, declared on the top-level `WebView::SettingsObserver` (`class WEBVIEW_API SettingsObserver`, `Settings.h:218`) as a sibling of the parameterless virtual callbacks at `Settings.h:224–240`: `virtual void anti_fingerprinting_changed() { }` — no parameters, non-const, returns `void`. `explicit SettingsObserver(Settings&)` (`Settings.h:221`) auto-registers through `Settings::add_observer({}, *this)` (`Settings.cpp:2049`), so the test shape `struct Observer : WebView::SettingsObserver { explicit Observer(WebView::Settings& settings) : SettingsObserver(settings) {} virtual void anti_fingerprinting_changed() override { ++changes; } size_t changes { 0 }; } observer(settings);` needs no further setup.
  - Notification semantics (frozen test `anti_fingerprinting_observer_is_notified_only_when_the_value_changes`): the callback fires only when the value actually changes. `set_anti_fingerprinting(true)` on an already-`true` setting must not notify (`changes` stays `1`); `true -> false` notifies (`changes` becomes `2`). Do not copy the unconditional sibling pattern of `set_restore_previous_session`.
  - Existing JSON entry points exercised by the frozen tests (declarations unchanged): `static Settings create(ByteString settings_path, Vector<String> platform_languages = {});` (`Settings.h:295`); `static Settings create_from_json(JsonValue const&);` (`Settings.h:298`, the other-process copy whose settings are never read from or written to a file); `enum class PersistChange { No, Yes };` with `void replace_with_json(JsonValue const&, PersistChange);` (`Settings.h:299–303`); `JsonValue serialize_json() const;` (`Settings.h:312`); and the diff helpers `static JsonObject changes_between(JsonObject const& from, JsonObject const& to);` / `static void apply_changes(JsonObject& settings, JsonObject const& changes);` (`Settings.h:315–316`).
  - Behavior those tests assert: `create(path)` on a missing file gives `anti_fingerprinting() == false` and `serialize_json()` a top-level `"antiFingerprinting"` member that is a JSON boolean `false`; `set_anti_fingerprinting(true)` writes the file so a later `create(path)` reads `true`; `serialize_json()` emits the key as a boolean for both values; a non-boolean saved value — `"true"`, `"yes"`, `1`, `[]`, `{}`, `null` — read through `create(path)` or through `create_from_json(json)` leaves `anti_fingerprinting()` `false` and re-serializes as boolean `false` (treated as absent, no truthy coercion, no crash); `replace_with_json(json, PersistChange::No)` applies `true -> false -> true` immediately to the getter and to `serialize_json()`, notifies observers only for keys whose serialized value differs (`Settings.cpp:694–776`), and with `PersistChange::No` does not write the file.
  - The `load_from_json()` named above is the private loader `void load_from_json(JsonValue const&);` (`Settings.h:466`) invoked by `create`, `create_from_json` and `replace_with_json` (which first calls `reset_to_defaults()`, so keys absent from the JSON return to their defaults); tests never call it directly and only observe the public behavior listed here.
- WebUI surface: `about:settings` privacy tab (`#tab-button-privacy`); checkbox `#anti-fingerprinting-toggle`. `loadSettings` carries boolean property `antiFingerprinting`. Changing the control sends `ladybird.sendMessage("setAntiFingerprinting", <bool>)`. The `SettingsUI` handler `setAntiFingerprinting` accepts only JSON booleans and ignores other types. Wire shape, following the pre-existing `about:settings` protocol already used by SettingsUI:
  - Page → UI process: `ladybird.sendMessage(<message name>, <JSON value>)`. The settings page asks for settings with `ladybird.sendMessage("loadCurrentSettings")` (existing call in `about-pages/settings.html`, served by `register_interface("loadCurrentSettings"sv, ...)` at `SettingsUI.cpp:91`).
  - UI process → page: `SettingsUI` sends the `loadSettings` message (`async_send_message("loadSettings"sv, ...)` from `load_current_settings()` at `SettingsUI.cpp:351` and from `broadcast_settings_change()` at `SettingsUI.cpp:357`). The page receives it as a `WebUIMessage` DOM event on `document` whose `detail.name === "loadSettings"` and whose `detail.data` is the settings JSON object — the frozen test listens for exactly that event and asserts `antiFingerprinting` is present, boolean, and correct there.
  - `loadSettings` payload: the JSON object built by `SettingsUI::serialize_settings()` must carry top-level `"antiFingerprinting": <bool>`; subsequent changes are re-broadcast as `loadSettings` carrying only the changed keys, so a live toggle (including one triggered from `setAntiFingerprinting`, without reloading `about:settings`) is visible in `loadSettings`.
  - `setAntiFingerprinting`: registered on the existing `register_interface(name, handler)` path, handler takes `JsonValue const& data` and returns without changing anything unless `data.is_bool()` — the same shape as `SettingsUI::set_global_privacy_control` (`SettingsUI.cpp:748`). Payloads `true` and `false` change, persist and broadcast; `"yes"`, `"true"`, `1`, `0`, `[]`, `{}` and `null` leave the current value and the settings file unchanged, and the browser keeps answering.
  - Control: `#anti-fingerprinting-toggle` is rendered in the privacy tab (`#tab-button-privacy`), takes its initial checked state from the delivered `loadSettings["antiFingerprinting"]`, and on change sends `ladybird.sendMessage("setAntiFingerprinting", toggle.checked)` — the same page-side pattern as `setGlobalPrivacyControl` in `about-pages/settings/privacy.js`.

### Activation semantics

- `Settings.json` is read once at startup. With no file value or `false`, behavior is unchanged.
- Changing the setting through `about:settings` persists it and broadcasts it through the existing `LoaderConfig` live-update path to already-running pages, cross-site iframes, existing dedicated workers, and the browser-process config used by UI pages. New tabs, frames, and workers created afterwards inherit it.
- External edits to `Settings.json` while the browser is running are not watched; restart is required.
- While enabled, this setting takes precedence over the HTTP `User-Agent` request header (including values derived from `--user-agent-preset` or per-site compatibility-mode UA overrides), `--user-agent-preset`, navigator compatibility mode set through `--expose-internals-object` + `window.internals.setNavigatorCompatibilityMode(...)`, `--default-time-zone`, `TZ`, configured `languages`, and the existing WebKit-mode `hardwareConcurrency` cap. Disabling restores those previously configured/native values.

### Public JS / HTTP observables

- `navigator.hardwareConcurrency` (window, iframe, worker).
- `navigator.userAgent`, `navigator.platform`, and page compatibility-mode observables (`navigator.vendor`, `navigator.productSub`, `navigator.appVersion`, WebGL `VENDOR` / `RENDERER`).
- HTTP `User-Agent` request header. While enabled, content requests — navigation, subresources/scripts, worker scripts, page and worker `fetch`, and iframe documents — send the same exact frozen Chrome-on-macOS UA string as `navigator.userAgent`: `Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36`. Disabled requests send the existing configured/preset/site-compatibility/default `User-Agent` header unchanged.
- `Date.prototype.getTimezoneOffset()`, `Intl.DateTimeFormat().resolvedOptions().timeZone`, local date fields.
- `navigator.language`, `navigator.languages`, and HTTP request header `Accept-Language`.
- `screen.width`, `screen.height`, `screen.availWidth`, `screen.availHeight`, `screen.colorDepth`, `screen.pixelDepth`, `screen.availLeft`, `screen.availTop`, `screen.isExtended`, `screen.devicePixelRatio`; CSS `device-*` media features; `window.innerWidth`, `window.innerHeight`, `clientWidth`, `clientHeight`.
- WebGL `getExtension("WEBGL_debug_renderer_info")` availability (governed by the separate patch; this setting must not change it).

### Test boundary

- C++ Settings unit tests: `Tests/LibWebView/TestAntiFingerprintingSettings.cpp`, using `WebView::Settings::create(temp_path)` and existing `serialize_json()` / JSON file APIs. No GUI and no real user profile.
- Real-browser Python integration tests: `Tests/LibWebView/test-anti-fingerprinting-*.py`, using the real `ladybird` executable in non-test-mode with `--headless --profile-path=<temp-profile>`. Create `<temp-profile>/config/Settings.json`. Never mutate `~/.config/Ladybird`.
- Follow existing public harness patterns: DevTools launch/evaluate helper (`test-user-agent-preset-reaches-child-frames.py` / `test-devtools-client-follows-the-tab.py`) for JS values and local HTTP observation; WebDriver helper (`test-webdriver-settings-changes.py`) for `about:settings` live toggling. Use a local HTTP server on `127.0.0.1` and `localhost` for cross-site iframe/header coverage.
- Available CLI/environment baselines used by tests: `--profile-path=<dir>`, `--default-time-zone=America/New_York` (and/or `TZ=America/New_York`), `--user-agent-preset=<name>` with an exact preset key from `Libraries/LibWebView/UserAgent.cpp` (`Chrome Linux Desktop`, `Chrome macOS Desktop`, `Firefox Linux Desktop`, `Firefox macOS Desktop`, `Safari macOS Desktop`, `Chrome Android Mobile`, `Firefox Android Mobile`, `Safari iOS Mobile`; e.g. `--user-agent-preset=Firefox Linux Desktop`), `--expose-internals-object`, and normal `Settings.json` load/restart.
- Navigator compatibility mode has no CLI flag and no `Settings.json` key. Tests establish a non-Chrome baseline by launching with `--expose-internals-object` and calling `window.internals.setNavigatorCompatibilityMode("gecko")` (accepted mode strings: `"chrome"`, `"gecko"`, `"webkit"`; IDL `undefined setNavigatorCompatibilityMode(InternalsNavigatorCompatibilityMode mode)`) from the page context. It sets `ResourceLoader::the().set_navigator_compatibility_mode(...)`, which is process-global for that page's renderer process, and realms created afterwards expose that mode — so call it before creating the iframe/worker/page fixture the test asserts on. The browser-process and UI default stays Chrome (`Web::default_navigator_compatibility_mode`).
- `test-web` is not suitable for timezone or language assertions: test mode forces UTC and empty platform languages (`{"en-US","en"}`), so it cannot produce a red result there, and no public test-web flag for this setting has been verified.

### Resolved plumbing facts (binding; no open questions)

- `Accept-Language` formatting is verified as a plain comma join with no `q` weights or spaces: enabled literal is exactly `en-US,en`; disabled follows the configured language list.
- Window and worker `navigator.platform` share the `web_html_default_platform()` seam in `Libraries/LibWeb/HTML/Navigator.cpp`.
- Timezone uses `Core::TimeZone::set_current_time_zone("UTC")` plus `clear_javascript_system_time_zone_cache()`; enabled UTC must also be pushed to worker processes and guarded against host `system_time_zone_changed` reverting it. Disabling requires explicitly restoring the previous zone, not merely clearing the cache.
- Screen bucketing belongs in `Page::web_exposed_screen_area()` and `web_exposed_available_screen_area()`, which feed both `screen.*` and CSS `device-*` media features, while leaving layout viewport values unchanged.
- Live updates use `LoaderConfig`, including `Application::update_ui_process_loader_config()` for UI pages.

## Behaviours

1. **Off/absent baseline.** With `antiFingerprinting` missing or `false`, all five surfaces behave exactly as the pre-existing build for the same profile, CLI flags, and host: configured UA preset/compatibility mode, host or `--default-time-zone` timezone, configured/host language list and `Accept-Language`, existing mode-dependent `hardwareConcurrency`, and real screen dimensions. Explicit `false` is indistinguishable from an absent key.

2. **Persistence and activation timing.** `antiFingerprinting` defaults to `false`, serializes as a top-level JSON boolean, and round-trips `true`/`false` through `Settings.json`. Startup reads the saved value. A change through `about:settings` persists and applies live. Direct edits to `Settings.json` while running are ignored until restart.

3. **hardwareConcurrency cap.** When enabled, every realm (top-level, cross-origin iframe, dedicated worker, all tabs/origins) reports `min(realLogicalProcessors, 4)`, with `1` as the unavailable-count fallback, never `0` and never exceeding `4`. On a host with four or more logical processors the value is literally `4`. The rule applies before existing compatibility-mode capping. Disabled behavior is unchanged, including the existing WebKit-mode 4/8 cap.

4. **Coherent identity and compatibility mode.** When enabled, every realm reports `navigator.userAgent` equal to the frozen Chrome-on-macOS preset and `navigator.platform` equal to `"MacIntel"`, with navigator compatibility mode `Chrome`. Pages therefore also report `navigator.vendor === "Google Inc."`, `navigator.productSub === "20030107"`, and WebGL masked strings `VENDOR === "WebKit"`, `RENDERER === "WebKit WebGL"`. The same identity strings appear in workers and cross-site iframes. This overrides `--user-agent-preset` and navigator compatibility mode set through `window.internals.setNavigatorCompatibilityMode(...)` in that renderer process. While enabled, HTTP `User-Agent` headers on all content requests — page and worker, including cross-site iframes and worker `fetch` — equal the frozen Chrome-on-macOS UA string, so the HTTP `User-Agent` header never contradicts `navigator.userAgent`; disabling restores the existing header behavior (configured preset, site compatibility, or default).

5. **UTC timezone.** When enabled, main pages, iframes, and dedicated workers use UTC: `getTimezoneOffset()` is `0` for both `new Date("2026-01-15T12:00:00Z")` and `new Date("2026-07-15T12:00:00Z")`; `Intl.DateTimeFormat().resolvedOptions().timeZone` is `"UTC"`; local date components match UTC. UTC remains in force across reloads, new tabs, and new workers, and host timezone-change notifications do not overwrite it while enabled.

6. **Pinned languages.** When enabled, `navigator.language === "en-US"` and `navigator.languages` equals the ordered values `["en-US", "en"]` in main pages, iframes, and dedicated workers, regardless of configured `languages` or host languages. Disabling restores the configured/derived list.

7. **Pinned Accept-Language.** When enabled, every HTTP request originating from content (navigation, subresources, and page/worker `fetch`) sends the exact header value `Accept-Language: en-US,en`, with no `q` values and no spaces. Disabled requests use the existing configured/derived header value.

8. **Screen bucketing.** When enabled, for positive real CSS-pixel values `bucket(v) = floor(v / 200) * 200` is applied to `screen.width`, `screen.height`, `screen.availWidth`, and `screen.availHeight`; `0` or negative real values yield `0`. There is no upward minimum to 200. All four exposed values are multiples of 200, `availWidth <= width`, `availHeight <= height`, and each enabled value is less than or equal to the corresponding disabled real value. `colorDepth` and `pixelDepth` remain `24`; `isExtended`, `availLeft`, `availTop`, and `devicePixelRatio` are unchanged.

9. **Layout viewport unaffected.** For the same window fixture, enabling the setting does not change `window.innerWidth`, `window.innerHeight`, `document.documentElement.clientWidth`, `document.documentElement.clientHeight`, or viewport-size media queries (`width`, `min-width`, `max-width`, `height`, and related viewport queries). CSS `device-width` / `device-height` media features follow the same bucketed values as `screen.*`, not real screen dimensions.

10. **Uniformity and live propagation.** Within one enabled session, values from Behaviours 3–8 are identical across tabs, distinct origins (including `127.0.0.1` and `localhost`), cross-site/out-of-process iframes, new workers, and workers that already existed before the toggle. No URL, origin, process, or worker gets different values, randomization, or an opt-out. Enabling/disabling through `about:settings` updates already-running pages, frames, and workers without restart.

11. **Precedence and restoration.** While enabled, Tier A values override CLI/persisted configuration for these surfaces. Disabling live — or restarting with `false`/absent — restores the previous configured UA preset/string and compatibility mode, configured/host languages and `Accept-Language`, host or `--default-time-zone` timezone (including explicit zone restoration), real screen values, and existing `hardwareConcurrency` behavior. Host timezone notifications cannot revert UTC while enabled.

12. **Separate WebGL patch independence and non-Tier-A boundaries.** The separately implemented WebGL GPU-string/debug-extension patch stays active regardless of this setting: toggling `antiFingerprinting` does not re-enable `WEBGL_debug_renderer_info` or alter its removal status; an integrated build with that patch keeps the extension unavailable under both setting states. This setting does not change `devicePixelRatio`, font availability/metrics, canvas 2D behavior, WebGL readPixels farbling, WebGL capability normalization, audio behavior, `navigator.deviceMemory`, `screen.availLeft`/`availTop`, or layout viewport.

## Examples (input → expected)

| Input / condition | Expected public observable |
|---|---|
| `Settings.json` absent or `{"antiFingerprinting": false}` | Setting is off; previously configured UA, timezone, languages, header, hardware count, and real screen behavior remain unchanged. |
| `Settings.json` `{"antiFingerprinting": true}`, host with 12 logical processors | `navigator.hardwareConcurrency === 4` in page, iframe, and worker. With setting off under default Chrome mode the same host reports `12`. |
| Same, host with 2 logical processors | `navigator.hardwareConcurrency === 2`. |
| Enabled, any origin/tab/frame | `navigator.userAgent === "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36"`; `navigator.platform === "MacIntel"`. |
| Enabled, page | `navigator.vendor === "Google Inc."`; `navigator.productSub === "20030107"`; `navigator.appVersion === "5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36"`. |
| Enabled, page WebGL | `gl.getParameter(gl.VENDOR) === "WebKit"`; `gl.getParameter(gl.RENDERER) === "WebKit WebGL"`. `getExtension("WEBGL_debug_renderer_info")` status is unchanged by the setting; where the separate removal patch is integrated it is `null` both enabled and disabled. |
| Enabled, timezone; also `new Date("2026-01-15T12:00:00Z").getTimezoneOffset()` and July equivalent | `0` and `0`; `Intl.DateTimeFormat().resolvedOptions().timeZone === "UTC"`. |
| Disabled, launched with `--default-time-zone=America/New_York` | January offset `300`; July offset `240`. |
| Enabled, languages (including configured `Settings.json` `"languages": ["fr-FR", "fr"]`) | `navigator.language === "en-US"`; `navigator.languages` is `["en-US", "en"]`. |
| Disabled, `"languages": ["fr-FR", "fr"]` | `navigator.language === "fr-FR"`; `navigator.languages` is `["fr-FR", "fr"]`; HTTP header is `"fr-FR,fr"`. |
| Enabled, HTTP request from page/subresource/fetch | Header value is exactly `en-US,en`. |
| Enabled, HTTP request `User-Agent` header (page navigation, subresources/scripts, worker scripts, page and worker `fetch`, iframe documents) | Header value is exactly `Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36`. |
| Disabled, HTTP request `User-Agent` header | Existing configured/default header value unchanged — the Ladybird default UA, the `--user-agent-preset` value, or a per-site compatibility UA, as before. |
| Disabled fixture reports `screen` width `1920`, height `1080`, availWidth `1920`, availHeight `1040` | Enabled reports width `1800`, height `1000`, availWidth `1800`, availHeight `1000`; `colorDepth === pixelDepth === 24`; `devicePixelRatio` unchanged. |
| Real screen dimension `0` or `1..199` | Enabled outputs `0` for that dimension; no upward rounding to `200`. |
| Same window fixture, disabled baseline reports `innerWidth = X` (for example `800`) | Enabled still reports `innerWidth = X` (for example `800`); `clientWidth`, `innerHeight`, and viewport media queries unchanged. `matchMedia("(device-width: " + screen.width + "px)")` matches the bucketed value. |
| `Settings.json` changed from `false` to `true` via `about:settings` while a page, cross-site iframe, and dedicated worker are running | Values from the table above appear in all three without restart; `Settings.json` contains `"antiFingerprinting": true`. Disabling restores baseline values. |
| `Settings.json` externally changed to `true` while the browser runs, then reloaded before restart | Page still sees disabled behavior; after restart it sees enabled behavior. |

## Errors

- **Missing settings file:** existing loader behavior; defaults apply, `antiFingerprinting` is off, browser starts normally.
- **Malformed JSON:** existing loader warning and default settings; `antiFingerprinting` resolves to `false`; browser does not crash.
- **Wrong JSON type for `antiFingerprinting`:** string, number, array, object, or `null` is treated as absent — effective value `false`, no truthy coercion, no crash; serialization writes boolean `false`.
- **Malformed WebUI message:** `setAntiFingerprinting` with non-boolean data is ignored without changing settings or crashing.
- **Unavailable or non-positive screen dimensions:** negative/zero real dimensions bucket to `0`; real values `1..199` bucket to `0` (no upward clamp, preserving “never reports larger than real”). `availWidth <= width` and `availHeight <= height` still hold. Non-integer screen dimensions do not arise at the public CSSOM integer boundary.
- **Unavailable logical processor count:** `hardwareConcurrency` returns `1`, never `0` or above `4` while enabled.

## Out of Scope

- Canvas 2D farbling or noise.
- WebGL `readPixels` farbling, GPU capability normalization, or changes to `getParameter` behavior beyond compatibility-mode vendor/renderer strings.
- Font and font-metric normalization.
- Letterboxing or any change to layout viewport dimensions.
- Quantizing `screen.devicePixelRatio` / `window.devicePixelRatio`.
- Audio farbling.
- Automatic UA version updates; the identity is the frozen Chrome/159-on-macOS preset.
- A Tor-grade policy engine, per-site exceptions, page opt-outs, or per-origin randomness.
- WebRTC IP handling.
- Normalizing `navigator.deviceMemory`, `screen.availLeft`, `screen.availTop`, `screen.isExtended`, `screen.orientation`, or viewport media queries.
- Reimplementing or reverting the separate WebGL GPU-string/debug-extension patch.