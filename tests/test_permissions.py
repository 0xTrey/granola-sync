import os
from pathlib import Path

import granola_email_drafter as drafter


def test_atomic_state_write_is_private_under_permissive_umask(tmp_path: Path):
    target = tmp_path / "state" / "state.json"
    previous = os.umask(0)
    try:
        drafter._atomic_write_json(target, {"synthetic": True})
    finally:
        os.umask(previous)

    assert (target.parent.stat().st_mode & 0o777) == 0o700
    assert (target.stat().st_mode & 0o777) == 0o600

    target.chmod(0o666)
    drafter._write_private_text(target, "replaced")
    assert (target.stat().st_mode & 0o777) == 0o600


def test_dry_run_preview_is_private_under_permissive_umask(tmp_path: Path):
    previous = os.umask(0)
    try:
        path = drafter._write_preview(
            tmp_path / "previews", meeting_date="2026-11-30", meeting_title="Synthetic meeting",
            doc_id="doc12345", recipients=["a@example.com"], subject="Subject", body="Body"
        )
    finally:
        os.umask(previous)

    assert (path.parent.stat().st_mode & 0o777) == 0o700
    assert (path.stat().st_mode & 0o777) == 0o600
