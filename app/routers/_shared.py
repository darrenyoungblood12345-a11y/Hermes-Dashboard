"""Helpers the routes of more than one section use. A section's package
(app/modules/<id>/) may import from here; it never imports another
section's package."""
from fastapi import Request

from app.deps import templates


def _form_error(request: Request, message: str, template: str = "partials/form_error.html", **context):
    """A rejected form submitted from a modal (New Project, Add widget, Add Model): the
    message goes into the form's own .form-error, and nothing else is swapped,
    so the modal stays open with everything that was typed or picked. A
    `template` other than the plain message says more there (a Board edit
    that was refused offers the card as it is now)."""
    return templates.TemplateResponse(
        request, template, {"message": message, **context},
        headers={"HX-Retarget": "find .form-error", "HX-Reswap": "innerHTML"},
    )
