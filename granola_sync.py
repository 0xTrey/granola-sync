"""
Granola Sync -- export Granola meeting notes to markdown files.

Reads from Granola's local cache via granola_reader, renders markdown
with YAML frontmatter, and tracks state to avoid redundant writes.
A macOS LaunchAgent triggers this hourly during business hours.

Usage:
    granola-sync sync [--days N] [--force] [--dry-run]
    granola-sync status
    granola-sync export <doc_id>
"""

import argparse
import fcntl
import hashlib
import json
import logging
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path

from granola_reader import GranolaReader

EXPORT_DIR = Path.home() / "Documents" / "granola-exports"
STATE_FILE = EXPORT_DIR / ".sync-state.json"
LOG_DIR = Path.home() / "Library" / "Logs" / "granola-sync"
STATE_VERSION = 1
DEFAULT_LOOKBACK_DAYS = 14
PRUNE_DAYS = 30

log = logging.getLogger("granola-sync")


def _write_private_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as handle:
            fd = -1
            handle.write(content)
    finally:
        if fd != -1:
            os.close(fd)


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

def setup_logging(verbose: bool = False):
    level = logging.DEBUG if verbose else logging.INFO
    log.setLevel(level)

    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S")

    console = logging.StreamHandler()
    console.setFormatter(fmt)
    log.addHandler(console)

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    LOG_DIR.chmod(0o700)
    file_handler = RotatingFileHandler(
        LOG_DIR / "sync.log", maxBytes=5 * 1024 * 1024, backupCount=3
    )
    (LOG_DIR / "sync.log").chmod(0o600)
    file_handler.setFormatter(fmt)
    log.addHandler(file_handler)


# ---------------------------------------------------------------------------
# State management
# ---------------------------------------------------------------------------

def load_state() -> dict:
    if not STATE_FILE.exists():
        return {"version": STATE_VERSION, "last_run": None, "meetings": {}}
    try:
        data = json.loads(STATE_FILE.read_text())
        if data.get("version") != STATE_VERSION:
            log.warning("State version mismatch, starting fresh")
            return {"version": STATE_VERSION, "last_run": None, "meetings": {}}
        return data
    except (json.JSONDecodeError, KeyError):
        log.warning("Corrupt state file, starting fresh")
        return {"version": STATE_VERSION, "last_run": None, "meetings": {}}


def save_state(state: dict):
    state["last_run"] = datetime.now().astimezone().isoformat()
    EXPORT_DIR.mkdir(parents=True, exist_ok=True)
    EXPORT_DIR.chmod(0o700)
    tmp = tempfile.NamedTemporaryFile(
        mode="w", dir=EXPORT_DIR, prefix=".sync-state-", suffix=".tmp", delete=False
    )
    try:
        json.dump(state, tmp, indent=2)
        tmp.close()
        os.chmod(tmp.name, 0o600)
        os.replace(tmp.name, STATE_FILE)
    except Exception:
        tmp.close()
        os.unlink(tmp.name)
        raise


def prune_state(state: dict, days: int = PRUNE_DAYS):
    cutoff = (datetime.now().astimezone() - timedelta(days=days)).isoformat()
    to_remove = [
        doc_id for doc_id, entry in state["meetings"].items()
        if entry.get("exported_at", "") < cutoff
    ]
    for doc_id in to_remove:
        del state["meetings"][doc_id]
    if to_remove:
        log.info("Pruned %d stale state entries", len(to_remove))


# ---------------------------------------------------------------------------
# Filename helpers
# ---------------------------------------------------------------------------

def slugify(text: str) -> str:
    text = re.sub(r"[^\w\s-]", "", text).strip().lower()
    return re.sub(r"[-\s]+", "-", text)[:60]


def make_filename(date_str: str, title: str, doc_id: str = "", existing: set = None) -> str:
    slug = slugify(title) or "untitled"
    name = f"{date_str}-{slug}.md"
    if existing and name in existing:
        name = f"{date_str}-{slug}-{doc_id[:8]}.md"
    return name


# ---------------------------------------------------------------------------
# Content rendering
# ---------------------------------------------------------------------------

def render_export(meeting: dict) -> str:
    """Render a full meeting export as frontmatter + markdown body."""
    doc_id = meeting["id"]
    title = meeting.get("title", "Untitled")
    date = meeting.get("date", "")
    start_time = meeting.get("start_time", "")
    end_time = meeting.get("end_time", "")
    attendees = meeting.get("attendees", [])
    panels = meeting.get("panels", [])
    user_notes = meeting.get("user_notes", "")
    transcript = meeting.get("transcript", [])
    now = datetime.now().astimezone().isoformat()

    # Extract companies from attendee emails
    companies = _extract_companies(attendees)

    # Compute content hash before adding exported_at (which changes each run)
    body = _render_body(title, date, start_time, end_time, attendees, panels, user_notes, transcript)
    content_hash = hashlib.sha256(body.encode()).hexdigest()[:16]

    # Build frontmatter
    attendees_json = json.dumps(
        [{"name": a.get("name", ""), "email": a.get("email", "")} for a in attendees],
        ensure_ascii=False,
    )
    fm_lines = [
        "---",
        f"id: {doc_id}",
        f"title: {title}",
        f"date: {date}",
    ]
    if start_time:
        fm_lines.append(f"start_time: {start_time}")
    if end_time:
        fm_lines.append(f"end_time: {end_time}")
    fm_lines.append(f"attendees_json: {attendees_json}")
    if companies:
        fm_lines.append(f"companies: {', '.join(companies)}")
    fm_lines.append(f"has_transcript: {'true' if transcript else 'false'}")
    fm_lines.append(f"exported_at: {now}")
    fm_lines.append(f"content_hash: {content_hash}")
    fm_lines.append("---")

    return "\n".join(fm_lines) + "\n\n" + body, content_hash


def _render_body(title, date, start_time, end_time, attendees, panels, user_notes, transcript):
    lines = [f"# {title}", ""]

    # Date/time line
    time_str = ""
    if start_time:
        try:
            st = datetime.fromisoformat(start_time)
            time_str = st.strftime("%H:%M")
            if end_time:
                et = datetime.fromisoformat(end_time)
                time_str += f" - {et.strftime('%H:%M')} {st.strftime('%Z') or 'CST'}"
        except ValueError:
            pass
    if time_str:
        lines.append(f"Date: {date}")
        lines.append(f"Time: {time_str}")
    else:
        lines.append(f"Date: {date}")

    # Attendees
    attendee_names = [a.get("name") or a.get("email", "") for a in attendees]
    attendee_names = [n for n in attendee_names if n]
    if attendee_names:
        lines.append(f"Attendees: {', '.join(attendee_names)}")
    lines.append("")

    # Summary (AI panels)
    lines.append("## Summary")
    lines.append("")
    if panels:
        for panel in panels:
            content = panel.get("content", "").strip()
            if content:
                lines.append(content)
                lines.append("")
    else:
        lines.append("(No AI summary available)")
        lines.append("")

    # User notes
    if user_notes and user_notes.strip():
        lines.append("## Notes")
        lines.append("")
        lines.append(user_notes.strip())
        lines.append("")

    # Transcript
    if transcript:
        lines.append("## Transcript")
        lines.append("")
        for entry in transcript:
            ts = ""
            if entry.get("timestamp"):
                ts = entry["timestamp"][:19].replace("T", " ")
            speaker = entry.get("speaker") or entry.get("source", "")
            text = entry.get("text", "")
            if ts:
                lines.append(f"{ts} [{speaker}] {text}")
            else:
                lines.append(f"[{speaker}] {text}")
        lines.append("")

    return "\n".join(lines)


def _extract_companies(attendees):
    personal = {
        "gmail.com", "yahoo.com", "hotmail.com", "outlook.com", "icloud.com",
        "me.com", "aol.com", "protonmail.com", "live.com",
        "resource.calendar.google.com",
    }
    domains = set()
    for a in attendees:
        email = a.get("email", "")
        if "@" in email:
            domain = email.split("@")[1].lower()
            if domain not in personal:
                domains.add(domain)
    return sorted(domains)


# ---------------------------------------------------------------------------
# Frontmatter parser (for downstream consumers)
# ---------------------------------------------------------------------------

def parse_frontmatter(filepath) -> dict:
    """Parse YAML-like frontmatter from an exported markdown file.

    Returns a dict of frontmatter fields. The attendees_json field is
    parsed back into a Python list.
    """
    filepath = Path(filepath)
    text = filepath.read_text()

    if not text.startswith("---"):
        return {}

    end = text.find("\n---", 3)
    if end == -1:
        return {}

    fm_block = text[4:end]
    result = {}
    for line in fm_block.split("\n"):
        if ": " not in line:
            continue
        key, value = line.split(": ", 1)
        key = key.strip()
        value = value.strip()
        if key == "attendees_json":
            try:
                value = json.loads(value)
            except json.JSONDecodeError:
                pass
        elif value == "true":
            value = True
        elif value == "false":
            value = False
        result[key] = value
    return result


# ---------------------------------------------------------------------------
# Sync engine
# ---------------------------------------------------------------------------

def sync(days: int = DEFAULT_LOOKBACK_DAYS, force: bool = False, dry_run: bool = False):
    EXPORT_DIR.mkdir(parents=True, exist_ok=True)
    EXPORT_DIR.chmod(0o700)

    # File lock
    lock_path = EXPORT_DIR / ".sync-lock"
    lock_fd = open(lock_path, "w")
    os.fchmod(lock_fd.fileno(), 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log.info("Sync already in progress, exiting")
        lock_fd.close()
        return

    try:
        _do_sync(days, force, dry_run)
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        lock_fd.close()


def _do_sync(days: int, force: bool, dry_run: bool):
    # Load Granola cache
    try:
        gr = GranolaReader()
    except FileNotFoundError as e:
        log.error("Granola cache not found: %s", e)
        sys.exit(2)

    # Check staleness
    try:
        age = gr.cache_age_seconds()
        if age > 7200:
            log.warning("Granola cache is %.1f hours old", age / 3600)
    except FileNotFoundError:
        pass

    state = load_state()
    meetings = gr.get_meetings(days=days)
    log.info("Found %d meetings in last %d days", len(meetings), days)

    # Filter to exportable meetings
    exportable = [
        m for m in meetings
        if m.get("has_panel") or m.get("has_transcript") or m.get("valid_meeting")
    ]
    log.info("Exportable: %d meetings", len(exportable))

    new_count = 0
    updated_count = 0
    unchanged_count = 0
    error_count = 0
    used_filenames = set()

    for m in exportable:
        doc_id = m["id"]
        try:
            full = gr.get_meeting_full(doc_id)
            content, content_hash = render_export(full)

            filename = make_filename(m["date"], m["title"], doc_id, used_filenames)
            used_filenames.add(filename)
            filepath = EXPORT_DIR / filename

            prev = state["meetings"].get(doc_id)

            if prev and not force:
                if prev["content_hash"] == content_hash:
                    unchanged_count += 1
                    # Keep the filename tracked
                    used_filenames.add(prev["export_path"])
                    continue

                # Content changed
                old_path = EXPORT_DIR / prev["export_path"]
                if prev["export_path"] != filename and old_path.exists():
                    if dry_run:
                        log.info("DRY RUN: would remove old file %s", prev["export_path"])
                    else:
                        old_path.unlink()
                        log.info("Removed old file: %s", prev["export_path"])

                if dry_run:
                    log.info("DRY RUN: would update %s", filename)
                else:
                    _write_private_text(filepath, content)
                    log.info("Updated: %s", filename)
                updated_count += 1
            else:
                # New export
                if dry_run:
                    log.info("DRY RUN: would create %s", filename)
                else:
                    _write_private_text(filepath, content)
                    log.info("Created: %s", filename)
                new_count += 1

            if not dry_run:
                state["meetings"][doc_id] = {
                    "content_hash": content_hash,
                    "export_path": filename,
                    "exported_at": datetime.now().astimezone().isoformat(),
                    "title": m["title"],
                }

        except Exception:
            log.exception("Failed to export %s (%s)", doc_id[:8], m.get("title", "?"))
            error_count += 1

    if not dry_run:
        prune_state(state, days=PRUNE_DAYS)
        save_state(state)

    log.info(
        "Synced %d new, %d updated, %d unchanged, %d errors",
        new_count, updated_count, unchanged_count, error_count,
    )


def export_single(doc_id_short: str):
    """Force-export a single meeting by ID (short IDs OK)."""
    gr = GranolaReader()
    state_data = gr._load()
    docs = state_data["documents"]

    # Resolve short ID
    if doc_id_short in docs:
        doc_id = doc_id_short
    else:
        matches = [k for k in docs if k.startswith(doc_id_short)]
        if len(matches) == 1:
            doc_id = matches[0]
        elif len(matches) > 1:
            log.error("Ambiguous ID '%s', matches: %s", doc_id_short, [m[:8] for m in matches])
            sys.exit(1)
        else:
            log.error("No document found matching '%s'", doc_id_short)
            sys.exit(1)

    EXPORT_DIR.mkdir(parents=True, exist_ok=True)
    EXPORT_DIR.chmod(0o700)
    full = gr.get_meeting_full(doc_id)
    content, content_hash = render_export(full)

    filename = make_filename(full["date"], full["title"], doc_id)
    filepath = EXPORT_DIR / filename
    _write_private_text(filepath, content)
    log.info("Exported: %s", filepath)

    # Update state
    state = load_state()
    state["meetings"][doc_id] = {
        "content_hash": content_hash,
        "export_path": filename,
        "exported_at": datetime.now().astimezone().isoformat(),
        "title": full["title"],
    }
    save_state(state)


def show_status():
    state = load_state()

    last_run = state.get("last_run", "never")
    meeting_count = len(state.get("meetings", {}))

    print(f"Last sync: {last_run}")
    print(f"Tracked meetings: {meeting_count}")
    print(f"Export dir: {EXPORT_DIR}")

    # Count actual files
    if EXPORT_DIR.exists():
        md_files = list(EXPORT_DIR.glob("*.md"))
        print(f"Export files: {len(md_files)}")

    # Cache age
    try:
        gr = GranolaReader()
        age = gr.cache_age_seconds()
        if age < 60:
            print(f"Granola cache age: {age:.0f}s")
        elif age < 3600:
            print(f"Granola cache age: {age / 60:.0f}m")
        else:
            print(f"Granola cache age: {age / 3600:.1f}h")
        if gr.is_stale(7200):
            print("Warning: cache is over 2 hours old")
    except FileNotFoundError:
        print("Granola cache: not found")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Sync Granola meeting notes to markdown")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command")

    p_sync = sub.add_parser("sync", help="Sync meetings to export folder")
    p_sync.add_argument("--days", type=int, default=DEFAULT_LOOKBACK_DAYS)
    p_sync.add_argument("--force", action="store_true", help="Re-export all, ignoring state")
    p_sync.add_argument("--dry-run", action="store_true", help="Preview changes without writing")

    sub.add_parser("status", help="Show sync status")

    p_export = sub.add_parser("export", help="Force-export a single meeting")
    p_export.add_argument("doc_id", help="Document ID (short IDs OK)")

    args = parser.parse_args()

    if not args.command:
        parser.print_help()
        sys.exit(1)

    setup_logging(verbose=args.verbose)

    if args.command == "sync":
        sync(days=args.days, force=args.force, dry_run=args.dry_run)
    elif args.command == "status":
        show_status()
    elif args.command == "export":
        export_single(args.doc_id)


if __name__ == "__main__":
    main()
