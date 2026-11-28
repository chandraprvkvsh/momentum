"""Calendar import: a local .ics file becomes a preview; only an accept adds fixed blocks. Read-only, no network."""

from __future__ import annotations

import re
from typing import Annotated

from fastapi import APIRouter, File, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse

from momentum.services import calendar_import, proposals
from momentum.web.core import redirect, render, session

router = APIRouter()
_BATCH = re.compile(r"[0-9a-f]{32}")


def _check_batch(c_db: object, batch_id: str) -> None:
    if not _BATCH.fullmatch(batch_id) or not calendar_import.rows(c_db, batch_id):  # type: ignore[arg-type]
        raise HTTPException(status_code=404, detail="No such import.")


@router.get("/calendar", response_class=HTMLResponse)
def calendar_page(request: Request) -> HTMLResponse:
    with session(request) as c:
        flash = c.flash
        batch = calendar_import.open_batch(c.db)
        items = calendar_import.rows(c.db, batch) if batch else []
        counts = {
            name: sum(1 for i in items if i["action"] == action)
            for name, action in (("new", "create"), ("changed", "update"), ("cancelled", "cancel"))
        }
        extra = flash or {}
        skipped = [
            {"label": label, "text": calendar_import.REASON_TEXT.get(reason, "was not imported")}
            for label, reason in extra.get("skipped", [])
        ]
        return render(
            c,
            "calendar.html",
            "Calendar import",
            flash=flash,
            batch=batch,
            items=items,
            counts=counts,
            skipped=skipped,
            notes=extra.get("notes", []),
            imported=calendar_import.imported_count(c.db),
            max_mib=calendar_import.MAX_BYTES // (1024 * 1024),
        )


@router.post("/calendar/import")
def import_file(request: Request, file: Annotated[UploadFile | None, File()] = None) -> RedirectResponse:
    with session(request) as c:
        if file is None or not file.filename:
            return redirect(c, "/calendar", "Choose a .ics file first.", "error")
        raw = file.file.read(calendar_import.MAX_BYTES + 1)
        try:
            res = calendar_import.preview(c.db, raw, now=c.now, tz=c.tz)
        except calendar_import.ImportRefused as exc:
            return redirect(c, "/calendar", str(exc), "error")
        skipped = [(s.label, s.reason) for s in res.skipped]
        if res.batch_id is None:
            text = (
                f"Nothing new: {res.unchanged} events are already imported."
                if res.unchanged
                else "Nothing in this file can be imported."
            )
            return redirect(c, "/calendar", text, skipped=skipped, notes=res.notes)
        return redirect(
            c,
            "/calendar",
            "Preview ready. Nothing is added until you accept it.",
            skipped=skipped,
            notes=res.notes,
        )


@router.post("/calendar/{batch_id}/accept")
def accept(batch_id: str, request: Request) -> RedirectResponse:
    with session(request) as c:
        _check_batch(c.db, batch_id)
        try:
            results = proposals.accept_all(c.db, batch_id, now=c.now)
        except (proposals.ProposalError, ValueError) as exc:
            return redirect(c, "/calendar", str(exc), "error")
        added = sum(len(r.created.get("time_blocks", [])) for r in results)
        changed = len(results) - added
        parts = []
        if added:
            parts.append(f"Added {added} events")
        if changed:
            parts.append(f"Changed {changed}")
        return redirect(c, "/calendar", (", ".join(parts) or "Nothing changed") + ".")


@router.post("/calendar/{batch_id}/discard")
def discard(batch_id: str, request: Request) -> RedirectResponse:
    with session(request) as c:
        _check_batch(c.db, batch_id)
        calendar_import.discard(c.db, batch_id, now=c.now)
        return redirect(c, "/calendar", "Discarded the preview. Nothing was added.")
