"""Economics-page actions: add, edit and remove a cost or an income row
(app/services/economics.py). Each answers with the fragment that takes the
form's place, as the other /actions routes do (app/routers/actions.py).

A change answers with its card, closes the dialog it came from and sends
economics-changed, so the balance and the other list reload with it. A
change the ledger refuses (economics.EconomicsError: a bad amount, too many
rows, a row gone, a file that can't be read) is said in the form's own
.form-error, and nothing else is swapped: the dialog stays open with what
was typed. Adding or removing a pool wallet adds or takes away a mining
section, which only the page itself can do: those answer with a reload.

A Remove (and an Edit whose form sends it) carries the row as the page
showed it, in "shown": the row's fields as JSON. When the row now under its
id is another one (economics.RowChanged: removed and its id taken, or
changed by hand meanwhile), nothing is changed and the answer is the list
as it is now, saying so.

The ledger is looked up on its module at every call, so a test (or the
module being rebuilt) can put its own functions in place.
"""
import json

from fastapi import APIRouter, Form, Request, Response

from app.deps import templates
from app.routers import partials_economics
from app.routers.actions import _form_error
from app.services import economics

router = APIRouter(prefix="/actions/economics")


def _saved(request: Request, card: str, focus: str):
    """A dialog's change, made: its card, the dialog closed, the rest told."""
    return partials_economics.render_card(request, card, changed=True, focus=focus, close_dialog=True)


def _reload():
    """The page again, with a mining section more or less (htmx: HX-Refresh)."""
    return Response(status_code=200, headers={"HX-Refresh": "true"})


def _shown(text: str | None) -> dict | None:
    """The row as the form showed it (its "shown" field), None from a form
    that sends none, and {} (which is no row) for anything but a JSON object."""
    if text is None:
        return None
    try:
        value = json.loads(text)
    except (ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def _changed_meanwhile(request: Request, card: str, message: str, focus: str, *, close_dialog: bool = False):
    """A Remove or Edit refused because its row isn't the one the page
    showed: the card as the ledger is now, with why above the list. Nothing
    changed, so the other cards aren't told."""
    return templates.TemplateResponse(request, f"partials/economics_{card}.html", {
        "balance": economics.get_balance(),
        "focus": focus,
        "close_dialog": close_dialog,
        "notice": message,
    })


@router.post("/costs")
def cost_add(request: Request, name: str = Form(""), amount: str = Form(""), cadence: str = Form(""),
             note: str = Form("")):
    try:
        economics.add_cost(name, amount, cadence, note)
    except economics.EconomicsError as error:
        return _form_error(request, str(error))
    # Focus goes back to Add cost, ready for the next one.
    return _saved(request, "costs", "econ-cost-add")


@router.post("/costs/{row_id}")
def cost_update(request: Request, row_id: str, name: str = Form(""), amount: str = Form(""),
                cadence: str = Form(""), note: str = Form(""), shown: str | None = Form(None)):
    try:
        economics.update_cost(row_id, name, amount, cadence, note, _shown(shown))
    except economics.RowChanged as error:
        return _changed_meanwhile(request, "costs", str(error), "econ-cost-add", close_dialog=True)
    except economics.EconomicsError as error:
        return _form_error(request, str(error))
    return _saved(request, "costs", f"econ-cost-{row_id}-edit")


@router.post("/costs/{row_id}/remove")
def cost_remove(request: Request, row_id: str, shown: str | None = Form(None)):
    try:
        economics.remove_cost(row_id, _shown(shown))
    except economics.RowChanged as error:
        return _changed_meanwhile(request, "costs", str(error), "econ-cost-add")
    except economics.EconomicsError as error:
        return _form_error(request, str(error))
    # The row's buttons went with it: focus goes to Add cost.
    return partials_economics.render_card(request, "costs", changed=True, focus="econ-cost-add")


@router.post("/income")
def income_add(request: Request, name: str = Form(""), amount: str = Form(""), cadence: str = Form(""),
               note: str = Form("")):
    try:
        economics.add_income(name, amount, cadence, note)
    except economics.EconomicsError as error:
        return _form_error(request, str(error))
    return _saved(request, "income", "econ-income-add")


@router.post("/income/pool")
def pool_add(request: Request, wallet: str = Form(""), name: str = Form("")):
    try:
        economics.add_pool_income(wallet, name)
    except economics.EconomicsError as error:
        return _form_error(request, str(error))
    return _reload()


@router.post("/income/{row_id}")
def income_update(request: Request, row_id: str, name: str = Form(""), amount: str | None = Form(None),
                  cadence: str = Form(""), note: str = Form(""), shown: str | None = Form(None)):
    # A pool wallet's form sends its name and note only (amount None).
    try:
        economics.update_income(row_id, name, amount, cadence, note, _shown(shown))
    except economics.RowChanged as error:
        return _changed_meanwhile(request, "income", str(error), "econ-income-add", close_dialog=True)
    except economics.EconomicsError as error:
        return _form_error(request, str(error))
    return _saved(request, "income", f"econ-income-{row_id}-edit")


@router.post("/income/{row_id}/remove")
def income_remove(request: Request, row_id: str, shown: str | None = Form(None)):
    # Asked before the remove: after it the row can't say what it was.
    pool = economics.find_pool_source(row_id) is not None
    try:
        economics.remove_income(row_id, _shown(shown))
    except economics.RowChanged as error:
        return _changed_meanwhile(request, "income", str(error), "econ-income-add")
    except economics.EconomicsError as error:
        return _form_error(request, str(error))
    if pool:
        return _reload()
    return partials_economics.render_card(request, "income", changed=True, focus="econ-income-add")
