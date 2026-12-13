"""Pure chain helper functions for JuteTransfer (no Streamlit dependency)."""

import pandas as pd
from datetime import date
from decimal import Decimal, ROUND_HALF_UP


# ---------------------------------------------------------------------------
# ERP status vocabulary / new-chain root eligibility (decision D1, 2026-09-03)
# ---------------------------------------------------------------------------

# Real ERP status ids (see vowerp3be src/juteProcurement/mr.py MR_STATUS_*),
# not the stale local 0/1/2 vocabulary this app used to assume.
ROOT_STATUS_LABELS = {
    21: "Draft", 1: "Open", 13: "Pending (Transfer)", 20: "Pending Approval",
    17: "Pending Approval", 3: "Approved", 4: "Rejected", 6: "Cancelled", 48: "Returned",
}

NEW_CHAIN_ROOT_STATUS = 13  # decision D1: only an ERP-Pending MR may start a NEW chain


def is_root_eligible_for_new_chain(status_id) -> bool:
    """True only for status 13 (Pending) — the ERP hand-off state.

    Existing chains (root already has children) keep working regardless of
    root status; this only gates starting a brand-new chain.
    """
    try:
        return int(status_id) == NEW_CHAIN_ROOT_STATUS
    except (TypeError, ValueError):
        return False


# ---------------------------------------------------------------------------
# Finalized root vs. a Pending root with markers left by an earlier approval
# (TKT-000439, 2026-12-13)
# ---------------------------------------------------------------------------
#
# The ERP's Reopen (vowerp3be mr.reopen_mr) clears the bill pass, the totals and
# approval_level but KEEPS branch_mr_no (so that a re-approval gets the same
# number back). A lorry that was approved by mistake, reopened and set to
# Pending therefore still carries an MR No. -- and the chain page used to read
# any MR No. as "already finalized" and offered nothing. A root is finalized
# only when all three hold: Approved (3), MR No. set, chain hops exist
# (finalize writes 3 + the number; un-finalize clears both and sets 13).

FINALIZED_ROOT_STATUS = 3

# What a reset as fresh entry clears on a Pending root, in display order.
# The supplier's invoice no / date / amount are NOT here: on a root that never
# came back from a chain they are the supplier's own bill (entered at the
# ERP's bill pass), and Reopen leaves them as well.
FRESH_RESET_FIELDS = (
    ("branch_mr_no", "MR No. {v} (left by an earlier approval — VoWERP's Reopen keeps it)"),
    ("bill_pass_no", "Bill pass no. {v}"),
    ("bill_pass_date", "Bill pass date {v}"),
    ("bill_pass_complete", "Bill pass marked complete"),
    ("tds_amount", "194Q TDS ₹{v:,.2f} (a Pending MR carries none)"),
)


def _present(value) -> bool:
    """A real value: not None / NaN / '' / 0."""
    if value is None:
        return False
    try:
        if pd.isna(value):
            return False
    except (TypeError, ValueError):
        pass
    if isinstance(value, str):
        return value.strip() != ""
    if isinstance(value, (int, float, Decimal)):
        return value != 0
    return True


def _int_or_none(value):
    try:
        return int(value) if _present(value) else None
    except (TypeError, ValueError):
        return None


def is_chain_finalized(status_id, branch_mr_no, has_chain: bool) -> bool:
    """True when the chain came back to the mill: Approved (3), MR No. set and
    chain hops present. An MR No. alone proves nothing (Reopen keeps it)."""
    return (bool(has_chain) and _present(branch_mr_no)
            and _int_or_none(status_id) == FINALIZED_ROOT_STATUS)


def leftover_markers(root: dict) -> list:
    """(field, label) for every marker of an earlier approval / finalize that a
    Pending (13) root still carries; [] for any other status. `root` has
    jute_mr column names (missing keys count as empty)."""
    if _int_or_none(root.get("status_id")) != NEW_CHAIN_ROOT_STATUS:
        return []
    out = []
    for field, label in FRESH_RESET_FIELDS:
        value = root.get(field)
        if field == "bill_pass_complete":
            if _int_or_none(value) == 1:
                out.append((field, label))
        elif _present(value):
            shown = float(value) if field == "tds_amount" else (
                _int_or_none(value) if field in ("branch_mr_no", "bill_pass_no") else value)
            out.append((field, label.format(v=shown)))
    return out


def fresh_entry_plan(root: dict, *, has_chain: bool = False, live_vouchers=(),
                     final_pos=()) -> dict:
    """What 'Reset as fresh entry' would clear on a root, and what stops it.

    root: the jute_mr row (column names). has_chain: hop MRs point at it.
    live_vouchers: voucher numbers of its live JUTE_BILLPASS accounting
    vouchers (status 3, not reversed). final_pos: printed numbers of Final
    transfer POs still carrying its marker.

    Returns {'markers': [(field, label)], 'blockers': [text], 'old_mr_no',
    'old_bill_pass_no'}. The reset may run only with markers and no blockers.
    """
    status = _int_or_none(root.get("status_id"))
    blockers = []
    if _int_or_none(root.get("transfer_mode")) not in (None, 0) or _present(root.get("src_jute_mr_id")):
        blockers.append("This MR is a transfer step or marked stock, not a gate-entry lorry.")
    elif status != NEW_CHAIN_ROOT_STATUS:
        if is_chain_finalized(status, root.get("branch_mr_no"), has_chain):
            blockers.append("The chain is finalized: use 'Un-finalize' on its last step instead.")
        elif status == FINALIZED_ROOT_STATUS:
            blockers.append("The MR is Approved in VoWERP. Reopen it there and set it to Pending "
                            "(VoWERP's Reopen reverses the bill pass and the accounting voucher).")
        else:
            blockers.append(f"Only a Pending (Transfer) MR can be reset (status "
                            f"'{ROOT_STATUS_LABELS.get(status, status)}').")
    if live_vouchers:
        blockers.append("Posted to accounting (voucher " + ", ".join(str(v) for v in live_vouchers)
                        + "). Reopen the MR in VoWERP so accounting reverses it; this app "
                        "never touches vouchers.")
    markers = leftover_markers(root)
    markers += [("final_po", f"Final transfer PO {no} left from an earlier finalize")
                for no in final_pos]
    return {"markers": markers, "blockers": blockers,
            "old_mr_no": _int_or_none(root.get("branch_mr_no")),
            "old_bill_pass_no": _int_or_none(root.get("bill_pass_no"))}


# ---------------------------------------------------------------------------
# Shared rounding helpers (used by live display, chain recalc, and posting)
# ---------------------------------------------------------------------------

def mr_date_problem(mr_date, latest_date=None, latest_no=None, today=None):
    """Why `mr_date` may not be used for a new MR number, or None when it may.

    Owner rule 2026-11-17: within one branch and financial year the MR number
    order follows the MR date order, so a new MR may not be dated before the
    latest MR already numbered there (the same day is fine). A date after
    today is refused too: one future-dated MR would freeze the branch.
    `latest_date` / `latest_no`: the newest numbered MR of that branch in
    mr_date's financial year (None when there is none yet).
    """
    if today is not None and mr_date > today:
        return (f"The date {mr_date:%d-%m-%Y} is after today. An MR dated in the future "
                "would block every MR of this branch until that day.")
    if latest_date is not None and mr_date < latest_date:
        no = f" (MR no. {latest_no})" if latest_no else ""
        return (f"The date {mr_date:%d-%m-%Y} is before the latest MR already made at this "
                f"branch, {latest_date:%d-%m-%Y}{no}. The earliest date allowed is "
                f"{latest_date:%d-%m-%Y}.")
    return None


def as_date(value):
    """A date from what a page or a query hands over (date, datetime,
    pandas Timestamp, 'YYYY-MM-DD...' text); None for nothing / NaT."""
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    if isinstance(value, str):
        try:
            return date.fromisoformat(value[:10])
        except ValueError:
            return None
    if pd.isna(value):
        return None
    if hasattr(value, "date") and callable(value.date):
        return value.date()
    return value


def received_date_problem(mr_date, came_from_date, what: str = "the step it came from"):
    """Owner rule 2026-11-17: an MR in a chain is never dated before where
    the lorry came from -- the previous transfer, or the gate entry for the
    first one. None when the date is fine."""
    came_from_date = as_date(came_from_date)
    if came_from_date is not None and mr_date < came_from_date:
        return (f"The date {mr_date:%d-%m-%Y} is before {what} ({came_from_date:%d-%m-%Y}). "
                f"Use {came_from_date:%d-%m-%Y} or later.")
    return None


def default_step_date(earlier_steps, gate_entry_date, today=None):
    """The date a new step starts with: the previous transfer's date, else the
    lorry's gate entry date (owner rule 2026-11-17 -- it used to be today)."""
    for step in reversed(list(earlier_steps or [])):
        found = as_date(step.get("mr_date"))
        if found is not None:
            return found
    return as_date(gate_entry_date) or today or date.today()


def edit_date_problem(new_date, old_date, lower_date=None, higher_date=None, today=None):
    """Why a SAVED MR may not be re-dated to `new_date`: (message, out_of_order).

    (None, False) when it may. out_of_order=True marks the one refusal an
    admin may overrule: the date leaves the window set by the neighbouring MR
    numbers of the branch (`lower_date` = latest date among lower numbers,
    `higher_date` = earliest among higher ones). The other two are final: a
    date in another month is another challan / number series, and a date
    after today would block the branch.
    """
    if (new_date.year, new_date.month) != (old_date.year, old_date.month):
        return (f"The date can only move within {old_date:%B %Y}: the challan number carries "
                "the month and every number series the year. For another month, delete the "
                "step and save it again.", False)
    if today is not None and new_date > today:
        return (f"The date {new_date:%d-%m-%Y} is after today.", False)
    if lower_date is not None and new_date < lower_date:
        return (f"The date {new_date:%d-%m-%Y} is before an earlier MR number of this branch "
                f"({lower_date:%d-%m-%Y}). To keep the date order, use {lower_date:%d-%m-%Y} "
                "or later.", True)
    if higher_date is not None and new_date > higher_date:
        return (f"The date {new_date:%d-%m-%Y} is after a later MR number of this branch "
                f"({higher_date:%d-%m-%Y}). To keep the date order, use {higher_date:%d-%m-%Y} "
                "or earlier.", True)
    return None, False


def _cascade_rate(original_rate: float, steps: list, up_to_index: int) -> float:
    """Round-then-cascade: round at kg level (2 decimals) at each step boundary.

    Starting from original_rate (per quintal), for each step from 1..up_to_index:
      apply pct increase -> convert to kg -> round to 2 -> back to quintal.
    Returns the final quintal rate.
    """
    # Treat missing rate as 0 for math (display layer is responsible for showing "—")
    if original_rate is None or original_rate != original_rate:  # None or NaN
        return 0.0
    rate_quintal = Decimal(str(original_rate))
    for i in range(1, up_to_index + 1):
        pct = Decimal(str(float(steps[i].get("pct_rate_increase", 0) or 0)))
        new_quintal = rate_quintal * (1 + pct / 100)
        # Round at kg level (2 decimals), then convert back to quintal
        rate_kg = (new_quintal / 100).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        rate_quintal = rate_kg * 100
    return float(rate_quintal)


def step_multiplier(pct_rate_increase, rate_multiplier=None) -> Decimal:
    """Exact Decimal multiplier of one step: 1 + pct/100, built from the %
    the user typed -- the same expression _cascade_rate uses for the screen.

    A caller that only has the float multiplier (1.0 + pct / 100.0) passes it
    as rate_multiplier: it is used when no pct is given or when the two
    disagree (the pct then does not describe this multiplier)."""
    pct = None
    try:
        if pct_rate_increase is not None and pct_rate_increase == pct_rate_increase:
            pct = Decimal(str(float(pct_rate_increase)))
    except (TypeError, ValueError):
        pct = None
    from_pct = None if pct is None else 1 + pct / 100
    if rate_multiplier is None:
        return from_pct if from_pct is not None else Decimal(1)
    given = Decimal(str(rate_multiplier))
    if from_pct is not None and abs(from_pct - given) < Decimal("0.000000001"):
        return from_pct
    return given


def hop_rate(rate_per_quintal, multiplier) -> tuple:
    """(quintal rate, kg rate) after one hop's mark-up, as floats.

    The multiplication is done in Decimal and the KG rate is rounded to 2
    decimals half-up -- exactly what _cascade_rate does for the screen, so
    the rate posted on MR / invoice lines is the rate the user saw. In float,
    13100 x 1.005 is 13165.499999999998, which lands on 131.65 per kg
    instead of 131.66 and left the invoice lines short of the invoice total."""
    if rate_per_quintal is None or rate_per_quintal != rate_per_quintal:
        return 0.0, 0.0
    quintal = Decimal(str(rate_per_quintal)) * Decimal(str(multiplier))
    rate_kg = (quintal / 100).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    return float(rate_kg * 100), float(rate_kg)


def _calculate_line_item_amount(weight: float, rate_per_quintal: float) -> float:
    """Amount = weight * rate / 100, rounded to 2 decimals (ROUND_HALF_UP).

    Single source of truth for per-item amount calculation.
    """
    return float(
        (Decimal(str(weight)) * Decimal(str(rate_per_quintal)) / Decimal('100'))
        .quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    )


def _calculate_step_totals(line_items: list, steps: list,
                           step_index: int) -> tuple:
    """Calculate totals for a step using round-then-cascade rounding.

    None/NaN weight or rate values are treated as 0 for math (the display layer
    is responsible for surfacing missing data clearly).

    Returns: (raw_sum_2decimal, rounded_total_0decimal, roundoff)
    """
    raw_sum = 0.0
    for li in line_items:
        w = li.get("weight")
        r = li.get("original_rate")
        weight = round(float(w), 0) if (w is not None and w == w) else 0.0
        orig_rate = float(r) if (r is not None and r == r) else 0.0
        if step_index > 0:
            effective_rate = _cascade_rate(orig_rate, steps, step_index)
        else:
            effective_rate = orig_rate
        raw_sum += _calculate_line_item_amount(weight, effective_rate)
    rounded_total = round(raw_sum, 0)
    roundoff = round(rounded_total - raw_sum, 2)
    return (raw_sum, rounded_total, roundoff)


# Columns shown in the compact monthly overview table
COMPACT_COLUMNS = [
    "Jute Gate Entry No", "MR DATE", "Jute Supplier", "Party Name",
    "Party Branch Address", "Item Quality",
    "Weight (KG)", "MR Rate", "Total Amount", "Claim Amount", "Net Total",
    "Transfer Chain", "Chain Status",
]


def _group_by_mr(df: pd.DataFrame) -> tuple[pd.DataFrame, dict]:
    """Group raw per-line-item dataframe into one row per jute_mr_id.

    Returns:
        (grouped_df, line_items_map) where line_items_map is
        {jute_mr_id: [{weight, original_rate, original_claim, original_claim_rate, item_quality}, ...]}
    """
    if df is None or df.empty:
        return df, {}

    line_items_map = {}
    grouped_rows = []

    def _opt_num(v):
        """Coerce to float, returning None for missing/invalid values.

        Distinguishes "missing data" (None) from "real zero" (0.0). Calculations
        can treat None as 0; the display layer can show '—' for missing values.
        """
        if v is None or not pd.notna(v):
            return None
        try:
            return float(v)
        except (ValueError, TypeError):
            return None

    for mr_id, group in df.groupby("jute_mr_id"):
        # Extract per-line-item details
        items = []
        for _, row in group.iterrows():
            w = _opt_num(row.get("Weight (KG)"))
            items.append({
                "weight": round(w, 0) if w is not None else None,
                "original_rate": _opt_num(row.get("MR Rate")),
                "original_claim": _opt_num(row.get("Claim Amount")),
                "original_claim_rate": _opt_num(row.get("Claim Rate")),
                "item_quality": row.get("Item Quality") or "Item",
            })
        line_items_map[int(mr_id)] = items

        # Aggregated row
        first = group.iloc[0].to_dict()
        total_weight = sum(li["weight"] or 0 for li in items)
        total_amount = group["Total Amount"].fillna(0).astype(float).sum()
        claim_amount = group["Claim Amount"].fillna(0).astype(float).sum()

        first["Weight (KG)"] = total_weight
        first["Total Amount"] = total_amount
        first["Claim Amount"] = claim_amount
        first["Net Total"] = total_amount - claim_amount
        first["MR Rate"] = (total_amount / total_weight * 100) if total_weight > 0 else 0.0

        # Combine qualities
        qualities = group["Item Quality"].dropna().unique()
        if len(qualities) > 1:
            first["Item Quality"] = " / ".join(str(q) for q in qualities)

        grouped_rows.append(first)

    grouped_df = pd.DataFrame(grouped_rows)
    return grouped_df, line_items_map


def _reconstruct_chain(chain_mrs: list[dict], root_co_id: int) -> list[dict]:
    """Reconstruct transfer chain order from MR records.

    Args:
        chain_mrs: List of MR dicts with jute_mr_id, src_com_id, owner_co_id, branch_id.
                   Must be sorted by jute_mr_id ASC.
        root_co_id: The root/source company's co_id.

    Returns:
        Ordered list of MR dicts representing the chain.
    """
    if not chain_mrs:
        return []

    # Ensure sorted by jute_mr_id for tie-breaking
    sorted_mrs = sorted(chain_mrs, key=lambda m: m["jute_mr_id"])

    visited = set()
    ordered = []
    current_co = root_co_id

    while True:
        # Find unvisited MR where src_com_id == current_co, lowest jute_mr_id first
        candidate = None
        for mr in sorted_mrs:
            if mr["jute_mr_id"] not in visited and mr.get("src_com_id") == current_co:
                candidate = mr
                break

        if candidate is None:
            break

        visited.add(candidate["jute_mr_id"])
        ordered.append(candidate)
        # Derive next current_co from this MR's owner
        current_co = candidate.get("owner_co_id") or candidate.get("co_id")

    return ordered


def _empty_transfer_step() -> dict:
    """Return a blank transfer step dict."""
    return {
        "company": "",
        "mr_no": None,
        "mr_date": None,
        "pct_rate_increase": 0.0,
        "mr_rate": 0.0,
        "total_amount": 0.0,
        "claim_amount": 0.0,
        "net_amount": 0.0,
        "warehouse_id": None,
        "challan_date": None,
        "lc_reference_no": "",
        "lc_date": None,
        "po_no_for_lc": "",
        "order_date_for_lc": None,
        "transfer_transport": True,
    }


def _build_chain_summary(steps: list) -> str:
    """Build a human-readable transfer chain summary string."""
    companies = [s["company"] for s in steps if s["company"]]
    if not companies:
        return "No transfers"
    return " -> ".join(companies)


def _get_chain_status(steps: list, source_co_branch: str) -> str:
    """Determine chain status based on whether it returns to source."""
    companies = [s["company"] for s in steps if s["company"]]
    if not companies:
        return "-"
    if companies and companies[-1] == source_co_branch:
        return "Complete"
    return f"{len(companies)} step(s)"


def _calculate_step_total_amount(step_index: int, line_items: list, step_dict: dict,
                                 steps: list, original_total_amount: float,
                                 use_new_rounding: bool = False) -> float:
    """Calculate total amount for a step using per-item rate chaining.

    Args:
        step_index: Current step number (0-indexed)
        line_items: List of dicts with 'weight', 'original_rate', 'original_claim' keys
        step_dict: Current step's data dict
        steps: List of all steps (for calculating cumulative rates)
        original_total_amount: Original total amount from source MR
        use_new_rounding: When True, use round-then-cascade with 2-decimal amounts

    Returns:
        Calculated total amount for this step (raw sum, not rounded)
    """
    if use_new_rounding:
        # Use shared calculation functions for consistency with posting
        raw_sum, _, _ = _calculate_step_totals(line_items, steps, step_index)
        return raw_sum

    if step_index == 0:
        # Step 1: Use original rates per item
        total = 0.0
        for line_item in line_items:
            qty = float(line_item.get("weight", 0) or 0)
            rate = float(line_item.get("original_rate", 0) or 0)
            total += qty * rate / 100.0
        return total
    else:
        # Step 2+: Apply cumulative % increases to each item's original rate
        cumulative_multiplier = 1.0
        for step_i in range(1, step_index):
            if steps and step_i < len(steps):
                step_pct = float(steps[step_i].get("pct_rate_increase", 0) or 0)
                cumulative_multiplier *= (1.0 + step_pct / 100.0)

        # Apply current step's % increase
        current_pct = float(step_dict.get("pct_rate_increase", 0) or 0)
        current_multiplier = cumulative_multiplier * (1.0 + current_pct / 100.0)

        # Calculate per-item amounts with current multiplier
        total = 0.0
        for line_item in line_items:
            qty = float(line_item.get("weight", 0) or 0)
            original_rate = float(line_item.get("original_rate", 0) or 0)
            effective_rate = original_rate * current_multiplier
            total += qty * effective_rate / 100.0

        return total


def _stored_amount(value):
    """A money figure read from the database as a float, or None when the
    row had none (None / NaN / not a number)."""
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return None
    return None if amount != amount else amount


def _recalculate_chain(steps: list, line_items: list, original_total_amount: float = 0.0,
                       use_new_rounding: bool = False) -> list:
    """Recalculate all derived values in a transfer chain.

    Uses total-based chaining: each step's raw total is prev_raw_total * (1 + pct/100).
    This is mathematically equivalent to per-item rate chaining (since all weights are
    fixed), but avoids errors caused by reconstructing per-item rates from rounded totals.

    For saved steps (step has 'saved_mr_id' set), the stored total_amount is used directly
    as both the display value and the prev_raw_total anchor for the next step. For unsaved
    editing steps, raw_total is computed from prev_raw_total and rounded only for display.

    When use_new_rounding=True, uses per-item round-then-cascade calculation via
    _calculate_step_totals() for consistent rounding with posting functions.

    Args:
        steps: List of transfer step dicts (mutated in place and returned).
        line_items: List of {weight, original_rate, original_claim} per line item.
        original_total_amount: The original source MR total amount (used for Step 1 base
                               when no saved total is available).
        use_new_rounding: When True, use round-then-cascade with 2-decimal amounts.

    Returns:
        The steps list with computed aggregates filled in.
    """
    claims = [float(li.get("original_claim") or 0) for li in line_items]
    total_weight = sum(round(float(li.get("weight") or 0), 0) for li in line_items)
    total_claim = round(sum(claims), 0)

    # Track the running total so unsaved steps can anchor on the previous
    # step's actual total (saved or calculated) rather than recalculating
    # from original rates with a cumulative multiplier.  This avoids the bug
    # where a saved step's rates diverge from what pct_rate_increase alone
    # would produce and subsequent unsaved steps show stale original values.
    prev_total = original_total_amount

    for i, step in enumerate(steps):
        if not step.get("company"):
            step["total_amount"] = 0
            step["claim_amount"] = 0
            step["net_amount"] = 0
            step["roundoff"] = 0.0
            step["weighted_avg_rate"] = 0.0
            continue

        if step.get("saved_mr_id"):
            # Saved step: the DB-stored money is authoritative. The claim and
            # the net are kept as stored too -- the ERP's net of a finalized
            # root carries 194Q TDS and the roundoff (what the P&L sums), so
            # recomputing it as total - claim showed a Net the ERP does not
            # have. Only a step without a stored figure gets the computed one.
            stored_total = float(step.get("total_amount") or 0)
            step["total_amount"] = round(stored_total, 0)
            step["roundoff"] = 0.0
            stored_claim = _stored_amount(step.get("claim_amount"))
            stored_net = _stored_amount(step.get("net_amount"))
            step["claim_amount"] = total_claim if stored_claim is None else stored_claim
            step["net_amount"] = (
                round(step["total_amount"] - step["claim_amount"], 0)
                if stored_net is None else stored_net
            )
            step["weighted_avg_rate"] = (
                step["total_amount"] / total_weight * 100
            ) if total_weight > 0 else 0.0
            prev_total = stored_total
        else:
            if use_new_rounding:
                # Per-item round-then-cascade calculation (consistent with posting)
                raw_sum, rounded_total, roundoff = _calculate_step_totals(
                    line_items, steps, i
                )
                step["total_amount"] = rounded_total
                step["roundoff"] = roundoff
                step["claim_amount"] = total_claim
                step["net_amount"] = round(rounded_total - total_claim, 0)
                step["weighted_avg_rate"] = (
                    rounded_total / total_weight * 100
                ) if total_weight > 0 else 0.0
                prev_total = raw_sum
            else:
                # Unsaved editing step: anchor on previous step's total
                if i == 0:
                    # Step 1 (source): use per-item calculation
                    calculated_total = _calculate_step_total_amount(
                        i, line_items, step, steps, original_total_amount
                    )
                else:
                    # Step 2+: apply this step's % increase to previous total
                    current_pct = float(step.get("pct_rate_increase", 0) or 0)
                    calculated_total = prev_total * (1.0 + current_pct / 100.0)

                rounded_total = round(calculated_total, 0)

                step["total_amount"] = rounded_total
                step["roundoff"] = round(rounded_total - calculated_total, 2)
                step["claim_amount"] = total_claim
                step["net_amount"] = round(rounded_total - total_claim, 0)
                step["weighted_avg_rate"] = (
                    rounded_total / total_weight * 100
                ) if total_weight > 0 else 0.0
                prev_total = calculated_total

    return steps


def _find_source_co_branch(selected_company_id, selected_branch_id,
                           co_branch_mapping: dict) -> str | None:
    """Find the co_branch label for the selected source company/branch by IDs."""
    for label, (co_id, branch_id) in co_branch_mapping.items():
        if co_id == selected_company_id and branch_id == selected_branch_id:
            return label
    return None
