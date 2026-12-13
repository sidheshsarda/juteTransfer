"""The seller invoice number this app stores in jute_mr.invoice_no (ERP TKT-000378).

GST allows an invoice number 16 characters; the ERP's old shape ran to 19 (MBGCPL/SI/26-27/154). Owner ruling
2026-12-01: invoices dated on or after 1 Nov 2026, of every company, print as <co>[/<branch>]/<yyyy>/<n>.
The ERP builds the number from sales_invoice.invoice_no every time it shows it; this app writes the same text
into jute_mr.invoice_no once, so the two formatters and their start date must agree.
"""

import re
from datetime import date, datetime
from pathlib import Path

import pytest

from src.jutetransfer import transfer
from src.jutetransfer.transfer import (
    SALES_INVOICE_SHORT_NO_FROM,
    _format_document_no,
    _format_sales_invoice_no,
)

from .fake_mysql import fake_db, scenario  # noqa: F401  (fixtures)
from .test_marked_stock import approve, move
from .test_transfer_po_flow import Chain, po_on  # noqa: F401  (po_on is a fixture)

ERP_FORMATTER = Path(__file__).resolve().parents[2] / "vowerp3be" / "src" / "sales" / "invoiceNumber.py"


def test_start_date_is_the_owners_first_of_november_2026():
    assert SALES_INVOICE_SHORT_NO_FROM == date(2026, 11, 1)


def test_start_date_is_the_first_of_a_month():
    """Edit mode moves an MR / invoice date only inside its calendar month and never rewrites the stored
    jute_mr.invoice_no, so a start date inside a month would let an edit leave the old shape behind."""
    assert SALES_INVOICE_SHORT_NO_FROM.day == 1


def test_start_date_equals_the_erps():
    """The ERP repo sits beside this one on the dev VM; skipped where it does not."""
    if not ERP_FORMATTER.exists():
        pytest.skip("vowerp3be is not checked out beside this repo")
    found = re.search(r"^SALES_INVOICE_SHORT_NO_FROM = date\((\d+), (\d+), (\d+)\)", ERP_FORMATTER.read_text(), re.M)
    assert found, "SALES_INVOICE_SHORT_NO_FROM not found in the ERP's src/sales/invoiceNumber.py"
    assert date(*map(int, found.groups())) == SALES_INVOICE_SHORT_NO_FROM


@pytest.mark.parametrize("number, co, branch, on, expected", [
    (30, "ACPL", None, date(2026, 11, 1), "ACPL/2627/30"),
    (30, "ACPL", "", date(2026, 11, 13), "ACPL/2627/30"),
    (154, "MBGCPL", None, date(2026, 11, 20), "MBGCPL/2627/154"),
    (36, "HVPL", "F", date(2026, 12, 2), "HVPL/F/2627/36"),
    (1, "EJM", "F", date(2027, 3, 31), "EJM/F/2627/1"),
    (1, "EJM", "F", date(2027, 4, 1), "EJM/F/2728/1"),
    (7, None, None, date(2026, 11, 5), "2627/7"),
])
def test_short_number_from_the_start_date(number, co, branch, on, expected):
    assert _format_sales_invoice_no(number, co, branch, on) == expected
    assert len(expected) <= 16


@pytest.mark.parametrize("number, co, branch, on, expected", [
    (30, "ACPL", None, date(2026, 10, 31), "ACPL/SI/26-27/30"),
    (1, "JTSPL", "", date(2026, 9, 3), "JTSPL/SI/26-27/1"),
    (1, "EJM", "F", date(2026, 3, 31), "EJM/F/SI/25-26/1"),
])
def test_older_invoice_keeps_the_number_it_was_issued_with(number, co, branch, on, expected):
    assert _format_sales_invoice_no(number, co, branch, on) == expected
    assert expected == _format_document_no(number, co, branch, on, document_type="SI")


@pytest.mark.parametrize("number", [None, 0])
def test_no_running_number_gives_empty_text(number):
    assert _format_sales_invoice_no(number, "ACPL", None, date(2026, 11, 5)) == ""
    assert _format_sales_invoice_no(number, "ACPL", None, date(2026, 10, 5)) == ""


def test_a_datetime_is_read_as_its_day():
    assert _format_sales_invoice_no(3, "ACPL", None, datetime(2026, 11, 1, 0, 0)) == "ACPL/2627/3"
    assert _format_sales_invoice_no(3, "ACPL", None, datetime(2026, 10, 31, 23, 59)) == "ACPL/SI/26-27/3"


def test_both_invoice_writers_use_the_one_formatter():
    """Chain hops (transfer.py) and marked moves (warehouse_stock_ops.py) are the only places that number an
    invoice; neither may build the 'SI' text on its own."""
    src = Path(transfer.__file__).parent
    for name in ("transfer.py", "warehouse_stock_ops.py"):
        code = (src / name).read_text()
        assert "_format_sales_invoice_no(" in code
        allowed = 1 if name == "transfer.py" else 0     # the branch for invoices before the start date
        assert code.count('document_type="SI"') == allowed, name


def test_chain_saved_in_november_stamps_the_short_number(scenario, po_on):  # noqa: F811
    """End to end on the in-memory database: hop A -> B on 2 Nov (step 1 books no invoice), back to the
    mill on 3 Nov with B's invoice. The same flow dated September stamps 'JTSPL/SI/26-27/1'
    (test_transfer_po_flow.test_finalize_reprices_the_root_books_the_invoice_and_writes_the_final_po)."""
    sc, db = scenario, scenario.db
    chain = Chain(sc)
    chain.save("B", mr_date=date(2026, 11, 2))
    result = chain.save("A", pct=0.5, mr_date=date(2026, 11, 3))

    assert db.row("jute_mr", jute_mr_id=sc.root)["invoice_no"] == "JTSPL/2627/1"   # B's invoice back to A
    # the running number in sales_invoice is untouched by the shape
    assert db.row("sales_invoice", invoice_id=result["invoice_id"])["invoice_no"] == 1


def test_marked_move_in_november_stamps_the_short_number(scenario):  # noqa: F811
    sc, db = scenario, scenario.db
    approve(sc)
    (result,) = move(sc, sc.root_lines, mr_date=date(2026, 11, 5))
    child = db.row("jute_mr", jute_mr_id=result["child_mr_id"])
    assert child["invoice_no"] == "EJM/F/2627/1"
