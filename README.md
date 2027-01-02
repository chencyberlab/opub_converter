# opub_converter

Convert DRM-free EPUB books into **BOOX Picco `.opub`** files **completely offline**. This repo contains **two independent converters** — use whichever fits you best:

| Tool | Dependencies | Internet needed | Output |
|---|---|---|---|
| **1. Native Python converter** (`epub2opub.py`) — **no setup, simplest offline option** | **Python 3 stdlib only** (no pip packages, no Chrome, no Boox files) | **Never — not even once** | Native OPUB writer; **confirmed opening with covers & text on a real Picco**; **42/42 IDPF EPUB 3 sample books pass strict structural validation** |
| **2. Offline Boox engine mirror** (`bin/opub.mjs`) — **bit-exact official output** | Node.js 22+, Chrome/Chromium/Edge (mirrored engine cache is local) | Only **once** to download Boox's engine (~65 MB), then never again | **Byte-identical** to `booxtiles.com` (only the per-run random `bookId` UUID differs) |

---

## Web GUI for both converters

```bash
python3 opub_gui.py
```

This opens a page in your browser, served from your own computer only (`127.0.0.1`). It needs nothing beyond Python 3. It is written for macOS, Windows (`py opub_gui.py`) and Linux; so far it has been tested on macOS.

![Web GUI — E-paper theme with live chapter preview](./docs/screenshot-epaper.png)

1. Drop EPUB files or a folder on the page.
2. Pick an **engine** from the list: *Native (beta)* or *Official (Boox)*. One engine runs at a time.
3. Press **Convert**. Books go through a queue one at a time, each showing how many percent of its chapters are done. **Stop** ends the current book and the rest of the queue.

- **First time with the official engine:** a setup panel checks for Node.js and Chrome/Edge, then downloads Boox's engine (~65 MB) with a progress bar. After that it works offline.
- **Preview:** the page reads the finished `.opub` back, so you see the cover and every section as the engine wrote them (not the Picco's exact page layout). Turn pages with the arrow keys, the buttons under the screen, or a tap on the page (left edge goes back). Images are drawn as black and white dots; untick *Show images in 1-bit dots* to see them as stored. Convert the same book with both engines to switch between the two files.
- **Save to:** files go to `output/` until you press *Change folder* and pick another one, for example the `BOOX TILE` drive of a Picco connected by USB. Your choice is remembered for next time. File names are the same as with the command-line tools (`book-native.opub`, `book.opub`). Existing files are kept unless you tick *Replace files that already exist*.
- **Theme:** pick *E-paper*, *Modern*, *Windows 95*, *macOS*, *Catppuccin*, *Gruvbox*, *Dracula*, or *CRT Terminal* at the top of the page. Themes with both light and dark variants show a switcher button beside the picklist (*Modern*, *macOS*, *Catppuccin* and *Gruvbox* follow your system until you press it); dark-only themes (*Dracula* and *CRT Terminal*) hide the switcher automatically. Your choice is remembered for next time.
- **Stopping:** press Ctrl+C in the terminal. Engine processes, including the hidden Chrome, end with the server, even if it crashes or is force-quit. Its temporary copies of your books are deleted when it stops; after a crash, the next start deletes them. Your EPUBs and converted files are never deleted.

| Modern theme (1-bit cover preview) | Windows 95 theme |
|---|---|
| ![Modern theme with cover preview](./docs/screenshot-modern.png) | ![Windows 95 theme with chapter preview](./docs/screenshot-win95.png) |

Options: `-o DIR` (output folder for this run), `--port N`, `--no-browser`, `--engine-dir DIR`.

---

## Option 1 — Native Python converter (works offline right now, zero downloads)

```bash
# Convert one or more EPUBs (writes .opub files into output/)
# --suffix native is recommended so filenames never collide with official files or Picco shelf entries
python3 epub2opub.py book1.epub book2.epub --suffix native

# Convert all EPUBs in a folder into a chosen output directory
python3 epub2opub.py path/to/epubs/ -o output/ --suffix native

# Folders convert in parallel automatically; set the number of jobs yourself if you prefer
python3 epub2opub.py path/to/epubs/ -j 4

# Overwrite existing local outputs / quiet mode
python3 epub2opub.py book1.epub --force
python3 epub2opub.py book1.epub -q
```

> **Important Picco shelf-cache tip (learned from on-device testing):** Picco's bookshelf database caches entries by filename/path. If you copy a `.opub` with the **same filename** as a book already on your shelf (or overwrite it via USB mass storage), Picco may show `"Open Failed"` and no cover even when the new file is perfectly valid. Use `--suffix native` (or a new filename) for a clean copy, or delete the old book from the shelf and let Picco refresh/restart before copying with the same name.

**Notes on the native converter:**
- Only **DRM-free** EPUBs are supported (Picco cannot read DRM-encrypted books either).
- PNG and BMP images always decode in pure Python. JPEG, GIF, and WEBP use built-in ImageIO on macOS, or Pillow / ImageMagick / ffmpeg if installed on Linux/Windows. Vector-only SVG pages use a local renderer (`rsvg-convert`, macOS `sips`, or ImageMagick) when available.
- Covers common EPUB typography and layout CSS (font sizing/weight/style, alignment, margins/padding, line-height, text-indent, colors, lists, tables, links, `<pre>`). For unusual books with complex CSS, MathML, or intricate layouts, use Option 2 below.

Run the self-contained tests (no Boox files or internet required):
```bash
python3 tests/test_native.py
python3 tests/test_robustness.py
python3 tests/test_gui.py
```

Inspect or compare `.opub` files (Python 3 stdlib):
```bash
# Print metadata, TOC, spine sections, cover slots
python3 tools/opub_inspect.py output/book-native.opub

# Extract embedded images (covers + body images) as PNGs and plain text (put scratch into .tmp/)
python3 tools/opub_inspect.py output/book-native.opub --extract .tmp/covers_out --text .tmp/book.txt

# Compare two .opub files (e.g. an official one vs a converted one)
python3 tools/opub_inspect.py --compare output/reference.opub output/book-native.opub
```

### Batch differential testing with IDPF EPUB 3 samples

When testing against the IDPF EPUB 3.0 sample suite (42 `.epub` files from `https://idpf.github.io/epub3-samples/30/samples.html`), keep the workspace tidy:

- **`output/`** (gitignored) holds **only `.opub` files** — official `<book>.opub` and native `<book>-native.opub` side by side.
- **`.tmp/`** (gitignored) holds temporary scripts, JSON reports, and extracted comparison artifacts.
- **`epub_examples/`** (gitignored) holds downloaded sample `.epub` files.

```bash
# 1. Native pure-Python conversion (100% offline, stdlib only) -> output/<stem>-native.opub
python3 epub2opub.py epub_examples/idpf_samples/*.epub --suffix native --out-dir output --force

# 2. Official Boox engine conversion (100% offline via mirrored engine-cache/) -> output/<stem>.opub
node bin/opub.mjs convert epub_examples/idpf_samples/*.epub --out-dir output --force

# 3. Strict structural validation of native outputs + differential comparison vs official
python3 tools/batch_compare.py --nat-dir output --off-dir output --suffix=-native
```

`tools/batch_compare.py` checks header bytes (`00 01 00 03`), R2/R3 offsets, chunk and `Link` table layouts (`TextRun` and `s0=2` image-link payloads), cross-reference bounds (`style_ref`, `image_index`, TOC and `f11` paragraph indices), absence of blank pages/paragraphs (including `<br>`-only ones) and black-on-black `bg` boxes, and compares official-vs-native text coverage, referenced image sizes, and TOC levels. It writes its JSON report to **`.tmp/compare_report.json`** (never inside `output/`; override with `--report`, or use `--details <name>` for per-book details).

---

## Option 2 — Mirrored official Boox engine (bit-exact OPUB output offline)

Uses Boox's own WebAssembly layout engine (`enginejs` from `booxtiles.com`) mirrored to your disk once, then run offline in headless Chrome with hard network isolation.

> **Disclaimer:** This project is an independent, unofficial tool and is **not affiliated with, endorsed by, or associated with BOOX (Onyx International)** in any way. No Boox software or assets are included in this repository — `fetch-engine` downloads them directly from `booxtiles.com` into your local `engine-cache/` folder for your own offline use. Use at your own risk and in compliance with applicable terms and laws.

### Requirements
- **Node.js 22+** (tested on Node 26)
- **Google Chrome, Chromium, or Microsoft Edge** installed locally
- **Python 3** (only for optional `inspect` helper)

### Commands

```bash
# 1. One-time download while online (~65 MB into engine-cache/, verified against pinned WASM SHA-1)
node bin/opub.mjs fetch-engine
node bin/opub.mjs status

# 2. Convert EPUBs 100% offline (default output: output/)
node bin/opub.mjs convert book1.epub book2.epub
node bin/opub.mjs convert path/to/epub_folder/ --out-dir output --force

# Check engine cache integrity offline
node bin/opub.mjs status

# Push .opub files over local Wi-Fi (no internet needed) while Picco's "Transfer" screen is open
node bin/opub.mjs push output/book1.opub --host 192.168.x.y
node bin/opub.mjs push output/book1.opub --discover

# Inspect / compare using the Python inspector wrapper
node bin/opub.mjs inspect output/book1.opub
node bin/opub.mjs inspect --compare reference.opub output/book1.opub
```

If Chrome isn't auto-detected, pass `--chrome "/path/to/chrome"` or set `CHROME_PATH`.
`engine-cache/`, `output/`, `.tmp/` (plus legacy `out/`, `out_native/`), and `*.epub` / `epub_examples/` are **gitignored** (Boox's engine, fonts, sample books, and generated `.opub` files are never committed to the repo).

---

## Getting books onto BOOX Picco without internet

1. **Direct USB mass-storage copy or microSD card (recommended, works on every firmware):**
   Connect Picco via USB-C (or insert its microSD card into your computer) and copy `.opub` files in **Finder / File Explorer** into the **`BOOX TILE`** folder. Don't use the `booxtiles.com` USB wizard — it loads online and always converts EPUB to OPUB.
2. **Firmware ≥ 1.1 native EPUB:** Picco firmware 1.1+ (Nov 2026+) opens DRM-free `.epub` files **copied directly** via USB mass storage or microSD card without OPUB conversion. (BOOX Tiles app/web still converts them.)
3. **Local Wi-Fi transfer:** Open **Transfer** on Picco, then `node bin/opub.mjs push <file.opub> --host <picco-ip>` (or `--discover`). Works over LAN with no internet.

## Repository layout

```
opub_gui.py                Web GUI for both converters (local server, stdlib only)
gui/                       GUI page and the guard that ends engines when the GUI stops
docs/                      Demo screenshots for this README
epub2opub.py               Native pure-Python CLI converter (Option 1, default -o output/)
native_opub/               Pure-Python native writer package (FlatBuffers, EPUB/CSS parser, images, OPUB packer)
tests/test_native.py       Self-contained native converter tests (stdlib unittest)
tests/test_robustness.py   Regression tests for crash-prone and damaged input
tests/test_gui.py          GUI tests (queue, previews, setup, process cleanup)

bin/opub.mjs               Node CLI for mirrored Boox engine (Option 2, default --out-dir output/)
src/                       Node helpers (engine mirroring, offline Chrome runner, CDP client, LAN push)
tools/opub_inspect.py      Pure-Python OPUB inspector, PNG/text extractor, and comparator
tools/batch_compare.py     Strict native OPUB validator + batch official-vs-native comparator (JSON -> .tmp/)

output/                    Gitignored clean output folder (only .opub files)
.tmp/                      Gitignored scratch folder (comparison JSON reports, temp scripts, extracted files)
epub_examples/             Gitignored local test EPUBs (e.g. epub_examples/idpf_samples/)
engine-cache/              Gitignored mirrored Boox WASM engine (only used by Option 2)
```

## Disclaimer & License

- **Unofficial project:** `opub_converter` has no affiliation with BOOX / Onyx International. "BOOX" and "BOOX Picco" are trademarks of their respective owners and are used here solely for compatibility reference.
- **Use at your own risk:** This software is provided *"as is"*, without warranty of any kind, for converting DRM-free books you have the right to use. Back up your files and device data as appropriate.
- **License:** Released under the [MIT License](./LICENSE) (applies to the code in this repository only; third-party assets downloaded locally via Option 2 remain subject to their respective owners' rights).
