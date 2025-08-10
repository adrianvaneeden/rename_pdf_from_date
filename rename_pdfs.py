#!/usr/bin/env python3
"""
PDF Renamer & Organiser
-----------------------
Scans a folder for PDFs, extracts a Billing Date or the end date
from a Billing Period, and renames files using a configurable template.
Moves files into Year/Month subfolders.

Default behaviours:
- If it finds "Billing Period: May 09 to Jun 09, 2025", it uses the END date (Jun 09, 2025).
- If it finds a "Billing Date" field, it uses that date.
- If both exist, "Billing Date" wins (configurable).
- Output filename can include the old filename.
- Destination is dest_root/YYYY/MM/<newname>.pdf

Usage:
    python rename_pdfs.py --source "C:\\path\\to\\pdfs" --dest "C:\\path\\to\\organised" --vendor "Quillbot"
    python rename_pdfs.py --source "/path/in" --dest "/path/out" --dry-run
"""

import argparse
import hashlib
import os, sys
import re
import shutil
from dataclasses import dataclass
from datetime import datetime
from typing import Optional, Tuple, List
from pathlib import Path


import fitz  # PyMuPDF
import yaml
import dateparser
from rich.console import Console
from rich.table import Table
from rich.progress import track

console = Console()

DEFAULT_CONFIG = {
    "prefer_billing_date_over_period": False,
    "rename_template": "{date} INVOICE {vendor} {old_name}.pdf",
    "date_output_format": "%Y-%m-%d",
    "vendor": "Quillbot",
    "patterns": {
        # Captures "Billing Period: May 09 to Jun 09, 2025" -> end date = "Jun 09, 2025"
        # "billing_period_regex": r"Billing\s*Period[:\s]+([A-Za-z]{3,9})\s+(\d{1,2})\s+to\s+([A-Za-z]{3,9})\s+(\d{1,2}),\s*(\d{4})",
        "billing_period_regex": r"Billing\s*Period[:—\s]*+([A-Za-z]{3,9})\s+(\d{1,2})\s+to\s+([A-Za-z]{3,9})\s+(\d{1,2}),\s*(\d{4})",
        # A few common "Billing Date" variants. We stop at first match.
        "billing_date_regexes": [
            r"Billing\s*Date[:\s]+([0-3]?\d/[0-1]?\d/\d{4})",               # 09/06/2025 or 9/6/2025
            r"Billing\s*Date[:\s]+(\d{4}-[0-1]?\d-[0-3]?\d)",               # 2025-06-09
            r"Billing\s*Date[:\s]+([A-Za-z]{3,9}\s+\d{1,2},\s*\d{4})",      # Jun 09, 2025
            r"Billing\s*Date[:\s]+(\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4})",       # 09 Jun 2025
        ],
    },
    "file_hash_history": True,             # Maintain a small hash log to avoid reprocessing unchanged files
    "history_file": ".processed_history.tsv",
    "max_pages_scan": 5,                   # Only scan first N pages for speed; set 0 to scan all pages
    "create_year_month_folders": True,
    "on_name_conflict": "increment",       # "increment" or "overwrite" or "skip"
    "dry_run": False
}


@dataclass
class ExtractionResult:
    date: Optional[datetime]
    source: str  # "billing_date", "billing_period_end", or "none"


def load_config(config_path: Optional[Path]) -> dict:
    cfg = DEFAULT_CONFIG.copy()
    if config_path and config_path.exists():
        with open(config_path, "r", encoding="utf-8") as f:
            user_cfg = yaml.safe_load(f) or {}
        # Deep merge with minimal complexity
        for k, v in user_cfg.items():
            if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                cfg[k].update(v)
            else:
                cfg[k] = v
    return cfg


def is_wsl() -> bool:
    # Fast, reliable signals first
    if os.environ.get("WSL_DISTRO_NAME") or os.environ.get("WSL_INTEROP"):
        return True

    # Heuristics via kernel release files
    try:
        rel = Path("/proc/sys/kernel/osrelease").read_text().lower()
        if "wsl" in rel:                      # e.g. "microsoft-standard-wsl2"
            return True
        if "microsoft" in rel and Path("/proc/sys/fs/binfmt_misc/WSLInterop").exists():
            return True                       # WSL1 often shows "Microsoft"
    except FileNotFoundError:
        pass

    # Older kernels:
    try:
        ver = Path("/proc/version").read_text().lower()
        if "microsoft" in ver and Path("/proc/sys/fs/binfmt_misc/WSLInterop").exists():
            return True
    except FileNotFoundError:
        pass

    return False

def wsl_version() -> str | None:
    """Return 'WSL2', 'WSL1', or None if not WSL."""
    if not is_wsl():
        return None
    try:
        rel = Path("/proc/sys/kernel/osrelease").read_text().lower()
        if "wsl2" in rel:
            return "WSL2"
        return "WSL1"
    except FileNotFoundError:
        return "WSL1"  # conservative default

def os_flavour() -> str:
    """
    Returns one of: 'windows', 'mac', 'wsl', 'linux', 'cygwin', 'msys'
    """
    if sys.platform.startswith("win"):
        return "windows"
    if sys.platform == "darwin":
        return "mac"
    if sys.platform == "cygwin":
        return "cygwin"
    if os.environ.get("MSYSTEM"):
        return "msys"  # Git Bash / MSYS2
    if sys.platform.startswith("linux"):
        return "wsl" if is_wsl() else "linux"
    return sys.platform


def windows_to_wsl(p: str) -> str:
    """Convert a Windows-style path to its WSL (/mnt/<drive>/...) form."""
    # Drive letters: C:\path -> /mnt/c/path
    m = re.match(r'^(?P<drive>[A-Za-z]):[\\/](?P<rest>.*)$', p)
    if m:
        rest = m.group('rest').replace('\\', '/')
        return f"/mnt/{m.group('drive').lower()}/{rest}"
    # Already POSIX-ish or ambiguous; normalise slashes
    return p.replace("\\", "/")


def wsl_to_windows(p: str) -> str:
    """Convert a WSL mount-style path (/mnt/<drive>/...) to a Windows path (X:\...)."""
    # /mnt/c/path -> C:\path
    m = re.match(r'^/mnt/([a-z])/(.*)$', p)
    if m:
        rest = m.group(2).replace('/', '\\')
        return f"{m.group(1).upper()}:\\{rest}"
    return p


def tolerant_os_path(s: str) -> Path:
    """Return a pathlib.Path normalized for use inside WSL from a Windows or WSL-style path."""
    try:
        # Prefer wslpath if available (when running inside WSL)
        return Path(wsl_to_windows(s))
    except Exception:
        return Path(windows_to_wsl(s))
    

def pdf_text(path: Path, max_pages: int) -> str:
    """Extract text (space-joined words) using PyMuPDF. Limits to first N pages if set."""
    text_chunks: List[str] = []
    with fitz.open(path) as doc:
        page_count = len(doc)
        end_page = page_count if max_pages in (0, None) else min(page_count, max_pages)
        for i in range(end_page):
            page = doc.load_page(i)
            # Extract words to be resilient to layout
            words = page.get_text("words")
            words_sorted = sorted(words, key=lambda w: (w[3], w[0]))  # by y2, then x1
            text = " ".join(w[4] for w in words_sorted)
            text_chunks.append(text)
    return "\n".join(text_chunks)


def parse_billing_period_end(text: str, pattern: str) -> Optional[datetime]:
    m = re.search(pattern, text, flags=re.IGNORECASE)
    if not m:
        return None
    # groups: 1=startMon, 2=startDay, 3=endMon, 4=endDay, 5=year
    end_mon_name = m.group(3)
    end_day = m.group(4)
    year = m.group(5)
    end_str = f"{end_mon_name} {end_day}, {year}"
    dt = dateparser.parse(end_str)
    return dt


def parse_billing_date(text: str, patterns: List[str]) -> Optional[datetime]:
    for pat in patterns:
        m = re.search(pat, text, flags=re.IGNORECASE)
        if m:
            s = m.group(1)
            dt = dateparser.parse(s)
            if dt:
                return dt
    return None


def sha256_file(path: Path, block_size: int = 65536) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(block_size)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def load_history(history_path: Path) -> dict:
    hist = {}
    if history_path.exists():
        for line in history_path.read_text(encoding="utf-8").splitlines():
            if not line.strip() or line.startswith("#"):
                continue
            # columns: sha256 \t original_path \t new_path \t date_used_iso
            parts = line.split("\t")
            if len(parts) >= 1:
                hist[parts[0]] = parts
    return hist


def append_history(history_path: Path, file_hash: str, original: Path, new_path: Path, date_used: datetime):
    with open(history_path, "a", encoding="utf-8") as f:
        f.write(f"{file_hash}\t{original}\t{new_path}\t{date_used.isoformat()}\n")


def determine_output_path(dest_root: Path, date_val: datetime, new_name: str, create_folders: bool, conflict: str) -> Path:
    target_dir = dest_root
    if create_folders:
        target_dir = dest_root / f"{date_val.year}" / f"{date_val.month:02d}"
        target_dir.mkdir(parents=True, exist_ok=True)
    candidate = target_dir / new_name

    if candidate.exists():
        if conflict == "skip":
            return candidate  # caller can decide to skip
        elif conflict == "overwrite":
            return candidate
        elif conflict == "increment":
            stem = candidate.stem
            suffix = candidate.suffix
            i = 1
            while True:
                cand = target_dir / f"{stem} ({i}){suffix}"
                if not cand.exists():
                    return cand
                i += 1
    return candidate


def extract_date_from_pdf(pdf_path: Path, cfg: dict) -> ExtractionResult:
    text = pdf_text(pdf_path, max_pages=cfg.get("max_pages_scan", 5))
    # 1) Try Billing Date if preferred
    if cfg.get("prefer_billing_date_over_period", True):
        dt = parse_billing_date(text, cfg["patterns"]["billing_date_regexes"])
        if dt:
            return ExtractionResult(dt, "billing_date")
        dt2 = parse_billing_period_end(text, cfg["patterns"]["billing_period_regex"])
        if dt2:
            return ExtractionResult(dt2, "billing_period_end")
        return ExtractionResult(None, "none")
    else:
        dt2 = parse_billing_period_end(text, cfg["patterns"]["billing_period_regex"])
        if dt2:
            return ExtractionResult(dt2, "billing_period_end")
        dt = parse_billing_date(text, cfg["patterns"]["billing_date_regexes"])
        if dt:
            return ExtractionResult(dt, "billing_date")
        return ExtractionResult(None, "none")


def main():
    parser = argparse.ArgumentParser(description="Rename & organise PDFs by Billing Date/Period.")
    parser.add_argument("--source", required=True, help="Folder of PDFs to process")
    parser.add_argument("--dest", required=True, help="Destination root folder")
    parser.add_argument("--vendor", default=None, help="Vendor name to embed in filename (overrides config.vendor)")
    parser.add_argument("--config", default="config.yaml", help="Path to config.yaml (optional)")
    parser.add_argument("--dry-run", action="store_true", help="Do not move/rename anything, just preview")
    args = parser.parse_args()

    source = Path(args.source).expanduser().resolve()
    dest = Path(args.dest).expanduser().resolve()

    if not source.exists() or not source.is_dir():
        console.print(f"[red]Source folder does not exist or is not a directory:[/red] {source}")
        return

    cfg = load_config(Path(args.config) if args.config else None)
    if args.vendor:
        cfg["vendor"] = args.vendor
    if args.dry_run:
        cfg["dry_run"] = True

    history = {}
    history_path = dest / cfg.get("history_file", ".processed_history.tsv")
    if cfg.get("file_hash_history", True):
        history = load_history(history_path)

    table = Table(title="PDF Rename Preview" if cfg.get("dry_run", False) else "PDF Rename Results")
    table.add_column("Original")
    table.add_column("Detected Date")
    table.add_column("Source")
    table.add_column("New Name / Status")

    pdfs = [p for p in source.glob("*.pdf")]
    if not pdfs:
        console.print(f"[yellow]No PDFs found in {source}[/yellow]")
        return

    for pdf in track(pdfs, description="Processing PDFs"):
        # If history is enabled, compute hash and skip if seen
        file_hash = None
        if cfg.get("file_hash_history", True):
            try:
                file_hash = sha256_file(pdf)
                if file_hash in history:
                    table.add_row(str(pdf.name), "-", "history", "Skipped (already processed)")
                    continue
            except Exception as e:
                console.print(f"[yellow]Warning: could not hash {pdf.name}: {e}[/yellow]")

        try:
            result = extract_date_from_pdf(pdf, cfg)
        except Exception as e:
            table.add_row(pdf.name, "-", "-", f"Error extracting text: {e}")
            continue

        if not result.date:
            table.add_row(pdf.name, "-", result.source, "[red]No date found[/red]")
            continue

        date_str = result.date.strftime(cfg.get("date_output_format", "%Y-%m-%d"))
        old_base = pdf.stem
        vendor = cfg.get("vendor", "Vendor")
        new_name = cfg.get("rename_template", "{date} INVOICE {vendor} {old_name}.pdf").format(
            date=date_str, vendor=vendor, old_name=old_base
        )

        target = determine_output_path(
            dest_root=dest,
            date_val=result.date,
            new_name=new_name,
            create_folders=cfg.get("create_year_month_folders", True),
            conflict=cfg.get("on_name_conflict", "increment")
        )

        if cfg.get("dry_run", False):
            table.add_row(pdf.name, date_str, result.source, f"(would save) {target.name}")
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists() and cfg.get("on_name_conflict") == "skip":
                table.add_row(pdf.name, date_str, result.source, f"Skipped (exists) {target.name}")
            else:
                shutil.copy2(pdf, target)  # copy to dest
                # you can use move if you want to relocate original:
                # shutil.move(pdf, target)
                table.add_row(pdf.name, date_str, result.source, f"Saved as {target.name}")
                if cfg.get("file_hash_history", True) and file_hash:
                    append_history(history_path, file_hash, pdf, target, result.date)

    console.print(table)


if __name__ == "__main__":
    main()
