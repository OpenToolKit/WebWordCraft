# 📘 WebWordCraft

**A free, open-source word processor that runs in your browser: no install, no sign-up, works offline.**

[WebWordCraft](https://opentoolkit.github.io/WebWordCraft/) packages the official [WordCraft](https://github.com/storytold/wordcraft) web release as an installable, offline-ready app with an **Offline only** mode switch. WordCraft is a modern word processor written in Rust.

### ✨ Features

- 📝 **Familiar workspace:** ribbon tabs, styles with live preview, lists, headings navigation, and keyboard shortcuts.
- 📄 **Open and save DOCX files:** supports `.docx`, `.odt`, `.rtf`, `.html`, `.md`, `.tex`, and `.txt`, imports legacy `.doc`, and exports PDF with selectable text.
- 🎨 **Page layout and design:** themes, style sets, tables, images, shapes, text wrapping, drop caps, watermarks, headers, footers, and page borders.
- 💬 **Review and references:** track changes, margin comments, offline spelling and grammar checks, tables of contents, footnotes, and citations.
- 🌙 **Light and dark themes:** switch appearance in the app to match your workspace.

### 🔒 Private and offline

- 💻 **Runs on your device:** No server receives, processes, or stores your documents.
- ✈️ **Works offline:** After the first load finishes caching in the background, everything works offline. Use the draggable **Offline only** pill in the bottom-left corner to block app network requests even while online.
- 📲 **Install as a local app:** Install it from your browser to open it from your desktop or home screen.
- 🔒 **No ads or telemetry:** No ads, no tracking, and no account sign-in.

<details>
<summary><strong>🛠️ Build locally</strong></summary>

<br>

1. Build from a local archive (skips GPG and checksum checks):

   ```bash
   python3 scripts/build.py --zip /path/to/wordcraft-web-VERSION.zip --out dist
   ```

   Or download the release in `VERSION` (`latest` by default, or pass `--version v0.21.0` to pin one) from GitHub and check its GPG signature and `SHA256SUMS.txt` (needs `gpg` and `gpgv`):

   ```bash
   python3 scripts/build.py --out dist
   ```

2. Run the smoke tests (the browser part needs `pip install --require-hashes -r requirements-test.txt`):

   ```bash
   python3 scripts/smoke_test.py --dist dist
   ```

3. Serve `dist/` on localhost to test the service worker and install prompt:

   ```bash
   python3 -m http.server 8765 --directory dist
   ```

4. Open `http://localhost:8765/` in a browser.

</details>

## Licenses

- This repository uses the Apache-2.0 license (see [LICENSE](./LICENSE)).
- The icons in [pwa/icons/](./pwa/icons/) come from [wordcraft](https://github.com/storytold/wordcraft) ([assets/app-icon/wordcraft-1024.png](https://github.com/storytold/wordcraft/blob/main/assets/app-icon/wordcraft-1024.png)) under the MIT or Apache-2.0 license (see [pwa/icons/LICENSE.txt](./pwa/icons/LICENSE.txt)).

---

Not affiliated with or endorsed by the [ArtCraft Team](https://github.com/storytold).
