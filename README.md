
# PDF Renamer & Organiser (Billing Date / Billing Period)

A small CLI that scans a folder of PDFs, extracts a **Billing Date** or the **end date of a Billing Period** (e.g., `Billing Period: May 09 to Jun 09, 2025`), and renames + files the PDFs into `YYYY/MM` subfolders.

## What it does

- Reads text from the first few pages of each PDF using **PyMuPDF**.
- Tries, in order (configurable):
  1. **Billing Date** via several common patterns
  2. **Billing Period** and takes the **end date**
- Creates a new filename using a template (defaults to: `YYYY-MM-DD INVOICE Quillbot OldFileName.pdf`).
- Places each file into `DEST/YYYY/MM/`.
- Keeps a small hash history to avoid reprocessing identical files.
- **Dry-run mode** so you can preview before you move anything.

## Install

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
# macOS/Linux: source .venv/bin/activate

pip install -r requirements.txt
```

## Run

Basic usage:

```bash
python rename_pdfs.py --source "C:\path\to\pdfs" --dest "C:\organised"
```

Set vendor in the filename:

```bash
python rename_pdfs.py --source "C:\in" --dest "C:\out" --vendor "Quillbot"
```

Preview only (no files written):

```bash
python rename_pdfs.py --source "/path/in" --dest "/path/out" --dry-run
```

## Config

Edit `config.yaml` to change:
- Which patterns are used for **Billing Date**
- The **Billing Period** regex (currently grabs the end date)
- The output filename template (`rename_template`)
- Whether to create `YYYY/MM` subfolders
- Conflict handling: `increment` | `overwrite` | `skip`

You can also change the **vendor** default there, or override with `--vendor`.

## Notes

- This extracts **text**; for image-only PDFs you need OCR first (e.g., run through Adobe OCR or Tesseract + OCRmyPDF), then run this tool.
- The script **copies** files to the destination by default. If you want to **move** instead, change `shutil.copy2(pdf, target)` to `shutil.move(pdf, target)` in the code.
- If both a **Billing Date** and a **Billing Period** are present, **Billing Date** wins by default (`prefer_billing_date_over_period: true`).

## Troubleshooting

- If dates are in a format not matched by the default patterns, add your own regex to `billing_date_regexes`.
- Set `max_pages_scan: 0` in `config.yaml` to scan all pages (slower).
- If you re-run and want to process files again even if identical, either delete `.processed_history.tsv` in your DEST, or set `file_hash_history: false`.

---

**Tested with Python 3.10+**. If you need me to package this as a single-file EXE for Windows, say the word and I’ll add a `pyinstaller` build recipe.
