"""Dedicated PDF review pipeline: parse → model → apply → re-render.

Independent from the DOCX rewrite path. Never edits PDF page coordinates in place.
"""

from rewrite_engine.pdf_review.pipeline import (
    ensure_pdf_review_model,
    render_pdf_review,
    apply_accepted_changes_to_pdf_review,
)

__all__ = [
    "ensure_pdf_review_model",
    "render_pdf_review",
    "apply_accepted_changes_to_pdf_review",
]
