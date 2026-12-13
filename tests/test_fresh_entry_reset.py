"""TKT-000439: a Pending root that still carries what an earlier ERP approval
left on it (VoWERP approve -> Reopen -> Pending keeps branch_mr_no) used to
look finalized, so no chain could start. 'Reset as fresh entry' clears those
markers (transfer.reset_root_as_fresh), on the fake sls database.

Scenario: the BALE lorry (root 28137 at Empire br 29) was approved in VoWERP as
MR No. 5 / bill pass 7 on 31-08-2026, reopened and set to Pending; MR No. 6 of
02-09-2026 exists after it at the same branch."""
import json
from datetime import date

import pytest

from src.jutetransfer import transfer
from src.jutetransfer.jute_mr_chain_helpers import (
    fresh_entry_plan, is_chain_finalized, leftover_markers,
)

from .fake_mysql import fake_db, scenario  # noqa: F401  (fixtures)
from .test_transfer_po_flow import Chain

OLD_MR_NO, OLD_BILL_PASS = 5, 7
REASON = "approved by mistake in VoWERP, reopened for transfer"


@pytest.fixture(autouse=True)
def _po_off(monkeypatch):
    monkeypatch.setenv("JT_TRANSFER_PO", "0")


def make_stale(sc, **extra):
    """The root as VoWERP's approve -> Reopen -> Pending leaves it."""
    cols = dict(branch_mr_no=OLD_MR_NO, jute_mr_date=date(2026, 8, 31),
                bill_pass_no=None, bill_pass_date=None, approval_level=None, status_id=13)
    cols.update(extra)
    sc.db.update("jute_mr", {"jute_mr_id": sc.root}, **cols)
    # a later MR of the branch, so the old numbers sit inside the series
    sc.db.insert("jute_mr", jute_mr_id=30001, branch_id=sc.a_branch, branch_mr_no=OLD_MR_NO + 1,
                 jute_mr_date=date(2026, 9, 2), bill_pass_no=OLD_BILL_PASS + 1,
                 bill_pass_date=date(2026, 9, 2), status_id=3, transfer_mode=0)


def root(sc):
    return sc.db.row("jute_mr", jute_mr_id=sc.root)


# --- the pure rules -------------------------------------------------------------------------

def test_an_mr_no_alone_is_not_finalized():
    assert is_chain_finalized(3, 171, True)
    assert not is_chain_finalized(13, 243, False)        # TKT-000439: Pending + leftover number
    assert not is_chain_finalized(13, 243, True)         # leftover number on an open chain
    assert not is_chain_finalized(3, 188, False)         # approved straight in VoWERP, no chain
    assert not is_chain_finalized(3, float("nan"), True)
    assert not is_chain_finalized(None, None, False)


def test_leftover_markers_are_only_read_on_a_pending_root():
    stale = {"status_id": 13, "branch_mr_no": 243, "bill_pass_no": 34841,
             "bill_pass_date": date(2026, 12, 9), "bill_pass_complete": 1, "tds_amount": 1544.0}
    assert [f for f, _ in leftover_markers(stale)] == [
        "branch_mr_no", "bill_pass_no", "bill_pass_date", "bill_pass_complete", "tds_amount"]
    assert leftover_markers(stale)[0][1].startswith("MR No. 243 ")
    assert leftover_markers({**stale, "status_id": 3}) == []
    fresh = {"status_id": 13, "branch_mr_no": float("nan"), "bill_pass_no": None,
             "bill_pass_complete": 0, "tds_amount": 0.0}
    assert leftover_markers(fresh) == []


@pytest.mark.parametrize("row, has_chain, words", [
    ({"status_id": 3, "branch_mr_no": 171, "transfer_mode": 0}, True, "Un-finalize"),
    ({"status_id": 3, "branch_mr_no": 188, "transfer_mode": 0}, False, "Reopen it there"),
    ({"status_id": 1, "transfer_mode": 0}, False, "Only a Pending"),
    ({"status_id": 13, "branch_mr_no": 5, "transfer_mode": 0, "src_jute_mr_id": 1}, False,
     "not a gate-entry lorry"),
    ({"status_id": 13, "branch_mr_no": 5, "transfer_mode": 1}, False, "not a gate-entry lorry"),
])
def test_what_stops_a_reset(row, has_chain, words):
    plan = fresh_entry_plan(row, has_chain=has_chain)
    assert len(plan["blockers"]) == 1 and words in plan["blockers"][0]


def test_a_live_accounting_voucher_stops_a_reset():
    plan = fresh_entry_plan({"status_id": 13, "branch_mr_no": 5, "transfer_mode": 0},
                            live_vouchers=["PUR-00722"])
    assert "PUR-00722" in plan["blockers"][0]
    assert plan["old_mr_no"] == 5


# --- the reset on the fake database --------------------------------------------------------------

def test_the_plan_lists_the_leftover_mr_no(scenario):
    make_stale(scenario)
    plan = transfer.plan_fresh_entry_reset(scenario.root)
    assert plan["blockers"] == [] and plan["has_chain"] is False
    assert [f for f, _ in plan["markers"]] == ["branch_mr_no"]
    assert plan["old_mr_no"] == OLD_MR_NO


def test_step_1_is_refused_while_the_old_mr_no_is_there(scenario):
    make_stale(scenario)
    with pytest.raises(ValueError, match="Reset as fresh entry"):
        Chain(scenario).save("B", mr_date=date(2026, 9, 1))
    assert scenario.db.count("jute_mr", src_jute_mr_id=scenario.root) == 0


def test_reset_clears_the_markers_logs_the_old_numbers_and_keeps_the_lorry(scenario):
    sc, db = scenario, scenario.db
    make_stale(sc, bill_pass_no=OLD_BILL_PASS, bill_pass_date=date(2026, 8, 31),
               bill_pass_complete=1)
    lines_before = db.rows("jute_mr_li", jute_mr_id=sc.root)
    before = root(sc)

    out = transfer.reset_root_as_fresh(sc.root, sc.user, REASON,
                                       expected_markers=["branch_mr_no", "bill_pass_no",
                                                         "bill_pass_date", "bill_pass_complete"])

    after = root(sc)
    assert (after["branch_mr_no"], after["bill_pass_no"], after["bill_pass_date"],
            after["bill_pass_complete"], after["status_id"]) == (None, None, None, 0, 13)
    kept = ("party_id", "party_branch_id", "jute_mr_date", "challan_no", "total_amount",
            "net_total", "po_id", "invoice_no")
    assert {k: after[k] for k in kept} == {k: before[k] for k in kept}
    assert db.rows("jute_mr_li", jute_mr_id=sc.root) == lines_before
    assert (out["old_mr_no"], out["old_bill_pass_no"], out["deleted_pos"]) == (
        OLD_MR_NO, OLD_BILL_PASS, [])

    log = db.rows("jt_change_log", jute_mr_id=sc.root)
    assert [(r["action"], r["reason"], r["user_id"]) for r in log] == [
        ("reset-fresh-entry", REASON, sc.user)]
    assert json.loads(log[0]["detail"])["old"]["branch_mr_no"] == OLD_MR_NO
    # the old numbers wait as freed slots, as after an un-finalize
    assert sorted((r["series"], r["doc_no"]) for r in db.rows("jt_freed_no")) == [
        ("billpass", OLD_BILL_PASS), ("mr", OLD_MR_NO)]


def test_after_the_reset_the_chain_runs_and_finalize_takes_the_old_mr_no_back(scenario):
    sc, db = scenario, scenario.db
    make_stale(sc)
    transfer.reset_root_as_fresh(sc.root, sc.user, REASON)
    chain = Chain(sc)
    chain.save("B", mr_date=date(2026, 9, 1))
    chain.save("A", pct=0.5, mr_date=date(2026, 9, 2))
    final = root(sc)
    assert (final["status_id"], final["branch_mr_no"]) == (3, OLD_MR_NO)


def test_a_non_zero_tds_is_cleared_the_erp_way(scenario):
    sc, db = scenario, scenario.db
    make_stale(sc, tds_amount=1379.0, net_total=1364000.0)
    out = transfer.reset_root_as_fresh(sc.root, sc.user, REASON)
    after = root(sc)
    assert after["tds_amount"] == 0.0
    assert after["net_total"] == round(after["total_amount"] - after["claim_amount"])
    assert any("194Q" in c for c in out["cleared"])


def test_nothing_is_written_when_the_confirmed_list_is_stale(scenario):
    sc, db = scenario, scenario.db
    make_stale(sc, bill_pass_no=OLD_BILL_PASS, bill_pass_date=date(2026, 8, 31))
    before = root(sc)
    with pytest.raises(ValueError, match="changed since"):
        transfer.reset_root_as_fresh(sc.root, sc.user, REASON, expected_markers=["branch_mr_no"])
    assert root(sc) == before and db.count("jt_change_log") == 0


@pytest.mark.parametrize("reason", ["", "   "])
def test_a_reason_is_required(scenario, reason):
    make_stale(scenario)
    with pytest.raises(ValueError, match="reason"):
        transfer.reset_root_as_fresh(scenario.root, scenario.user, reason)
    assert root(scenario)["branch_mr_no"] == OLD_MR_NO


def test_a_live_voucher_refuses_the_reset_and_a_reversed_one_does_not(scenario):
    sc, db = scenario, scenario.db
    make_stale(sc)
    voucher = db.insert("acc_voucher", co_id=sc.a_co, branch_id=sc.a_branch, acc_voucher_type_id=4,
                        acc_financial_year_id=1, updated_by=21,
                        voucher_no="PUR-00722", voucher_date=date(2026, 8, 31),
                        source_doc_type="JUTE_BILLPASS", source_doc_id=sc.root, status_id=3,
                        is_reversed=0, active=1)
    with pytest.raises(ValueError, match="PUR-00722"):
        transfer.reset_root_as_fresh(sc.root, sc.user, REASON)
    assert root(sc)["branch_mr_no"] == OLD_MR_NO
    db.update("acc_voucher", {"acc_voucher_id": voucher}, is_reversed=1)   # VoWERP's Reopen
    transfer.reset_root_as_fresh(sc.root, sc.user, REASON)
    assert root(sc)["branch_mr_no"] is None


def test_an_approved_root_is_refused(scenario):
    make_stale(scenario, status_id=3)
    with pytest.raises(ValueError, match="Reopen it there"):
        transfer.reset_root_as_fresh(scenario.root, scenario.user, REASON)


def test_a_fresh_root_has_nothing_to_reset(scenario):
    with pytest.raises(ValueError, match="nothing left to reset"):
        transfer.reset_root_as_fresh(scenario.root, scenario.user, REASON)


def test_only_an_admin_may_reset(scenario, monkeypatch):
    from src.jutetransfer import access
    make_stale(scenario)

    def refuse(user_id):
        raise PermissionError("admins only")
    monkeypatch.setattr(access, "require_admin", refuse)
    with pytest.raises(PermissionError):
        transfer.reset_root_as_fresh(scenario.root, scenario.user, REASON)
    assert root(scenario)["branch_mr_no"] == OLD_MR_NO


def test_an_open_chain_with_a_leftover_number_is_reset_and_its_hops_kept(scenario):
    """A Pending root with hops AND an MR No. (not finalized): a later step is
    refused in words; deleting the chain does not re-price the root from
    step 1; the reset clears the number and leaves the hop alone."""
    sc, db = scenario, scenario.db
    db.update("jute_mr", {"jute_mr_id": sc.root}, jute_mr_date=date(2026, 8, 31))
    chain = Chain(sc)
    hop = chain.save("B", pct=1.0, mr_date=date(2026, 9, 1))["mr_id"]
    make_stale(sc)                                       # the number arrives afterwards
    with pytest.raises(ValueError, match="Reset as fresh entry"):
        chain.save("C", mr_date=date(2026, 9, 2))
    plan = transfer.plan_fresh_entry_reset(sc.root)
    assert plan["has_chain"] and plan["blockers"] == []
    transfer.reset_root_as_fresh(sc.root, sc.user, REASON)
    assert root(sc)["branch_mr_no"] is None
    assert db.count("jute_mr", jute_mr_id=hop) == 1
    chain.save("C", mr_date=date(2026, 9, 2))             # the chain continues


def test_deleting_an_open_chain_does_not_reprice_a_root_with_a_leftover_number(scenario):
    sc, db = scenario, scenario.db
    db.update("jute_mr", {"jute_mr_id": sc.root}, jute_mr_date=date(2026, 8, 31))
    chain = Chain(sc)
    chain.save("B", pct=1.0, mr_date=date(2026, 9, 1))
    make_stale(sc)
    rates = [l["rate"] for l in db.rows("jute_mr_li", jute_mr_id=sc.root, active=1)]
    out = chain.delete_from(1)
    assert out["reverted"] is False
    assert [l["rate"] for l in db.rows("jute_mr_li", jute_mr_id=sc.root, active=1)] == rates
    assert root(sc)["status_id"] == 13
