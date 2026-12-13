"""Database queries for JuteTransfer application."""

import pandas as pd
from typing import Optional, Tuple
from datetime import date, datetime
from .database import DatabaseConnection


# ---------------------------------------------------------------------------
# Cached master data loaders — hit DB once, reuse in-memory
# ---------------------------------------------------------------------------

def load_companies() -> pd.DataFrame:
    """Load all companies (no cache - always fresh from database)."""
    return DatabaseConnection.execute_query(
        "SELECT co_id, co_name, co_prefix FROM co_mst ORDER BY co_name"
    )


def load_branches() -> pd.DataFrame:
    """Load all branches (no cache - always fresh from database)."""
    return DatabaseConnection.execute_query(
        "SELECT branch_id, branch_name, co_id FROM branch_mst ORDER BY branch_name"
    )


def load_warehouses() -> pd.DataFrame:
    """Load all warehouses (no cache - always fresh from database)."""
    return DatabaseConnection.execute_query(
        "SELECT warehouse_id, warehouse_name, warehouse_type, branch_id FROM warehouse_mst ORDER BY warehouse_name"
    )


# ---------------------------------------------------------------------------
# Derived lookup functions — filter cached DataFrames, no DB calls
# ---------------------------------------------------------------------------

def get_companies() -> dict:
    """Return {company_name: company_id} from cached data."""
    df = load_companies()
    if df is not None and not df.empty:
        return {name: int(cid) for name, cid in zip(df['co_name'], df['co_id'])}
    return {}


def get_branches_by_company(company_id: int) -> dict:
    """Return {branch_name: branch_id} for a company from cached data."""
    df = load_branches()
    if df is None or df.empty:
        return {}
    filtered = df[df['co_id'] == int(company_id)]
    return {name: int(bid) for name, bid in zip(filtered['branch_name'], filtered['branch_id'])}


def get_company_branch_options() -> Tuple[list, dict]:
    """Return company-branch dropdown options from cached data."""
    cos = load_companies()
    brs = load_branches()
    if cos is None or brs is None or cos.empty or brs.empty:
        return [""], {}
    merged = brs.merge(cos, on='co_id')
    merged['co_branch_label'] = merged['co_prefix'] + '-' + merged['branch_name']
    merged = merged.sort_values(['co_prefix', 'branch_name'])
    options = [""] + merged['co_branch_label'].tolist()
    mapping = {row['co_branch_label']: (int(row['co_id']), int(row['branch_id']))
               for _, row in merged.iterrows()}
    return options, mapping


def _get_financial_year_bounds(ref_date: Optional[date] = None) -> Tuple[datetime, datetime]:
    """FY bounds (April 1 – March 31) containing ref_date; defaults to today."""
    d = ref_date or datetime.now().date()
    if d.month >= 4:
        return datetime(d.year, 4, 1), datetime(d.year + 1, 3, 31)
    return datetime(d.year - 1, 4, 1), datetime(d.year, 3, 31)


def get_next_mr_number(co_id: int, branch_id: int) -> int:
    """Get the next MR number for a company/branch in the current financial year.

    Financial year is April to March.

    Args:
        co_id: Company ID
        branch_id: Branch ID

    Returns:
        int: Next MR number (max + 1)
    """
    fy_start, fy_end = _get_financial_year_bounds()

    df = DatabaseConnection.execute_query(
        """
        SELECT COALESCE(MAX(branch_mr_no), 0) AS max_mr_no
        FROM jute_mr
        WHERE branch_id = :branch_id
        AND jute_mr_date BETWEEN :fy_start AND :fy_end
        """,
        {
            "branch_id": branch_id,
            "fy_start": fy_start.strftime('%Y-%m-%d'),
            "fy_end": fy_end.strftime('%Y-%m-%d')
        }
    )

    if df is not None and not df.empty:
        return int(df['max_mr_no'].iloc[0]) + 1
    return 1


def get_next_mr_numbers_batch(co_branch_counts: dict) -> dict:
    """Get next MR numbers for multiple company/branch pairs in one batch.

    Instead of one DB call per row, makes one call per unique (co_id, branch_id) pair.

    Args:
        co_branch_counts: Dict mapping (co_id, branch_id) to count of numbers needed

    Returns:
        Dict mapping (co_id, branch_id) to list of sequential MR numbers
    """
    fy_start, fy_end = _get_financial_year_bounds()
    result = {}

    for (co_id, branch_id), count in co_branch_counts.items():
        df = DatabaseConnection.execute_query(
            """
            SELECT COALESCE(MAX(branch_mr_no), 0) AS max_mr_no
            FROM jute_mr
            WHERE branch_id = :branch_id
            AND jute_mr_date BETWEEN :fy_start AND :fy_end
            """,
            {
                "branch_id": branch_id,
                "fy_start": fy_start.strftime('%Y-%m-%d'),
                "fy_end": fy_end.strftime('%Y-%m-%d')
            }
        )

        base = int(df['max_mr_no'].iloc[0]) + 1 if df is not None and not df.empty else 1
        result[(co_id, branch_id)] = list(range(base, base + count))

    return result


def get_jute_mr_with_line_items(
    year: int,
    month: int,
    company_id: Optional[int] = None,
    branch_id: Optional[int] = None,
    transfer_mode: int = 0
) -> pd.DataFrame:
    """Fetch Jute MR records joined with line items.
    
    Args:
        year: Year to filter by
        month: Month to filter by
        company_id: Optional company ID to filter by
        branch_id: Optional branch ID to filter by
        
    Returns:
        pd.DataFrame: DataFrame with MR and line item data
    """
    query = """
        SELECT
            mr.jute_mr_id AS `jute_mr_id`,
            li.jute_mr_li_id AS `jute_mr_li_id`,
            mr.jute_gate_entry_no AS `Jute Gate Entry No`,
            mr.jute_gate_entry_date AS `Jute Gate Entry Date`,
            p.po_no AS `PO.No.`,
            p.po_date AS `PO DATE`,
            mr.branch_mr_no AS `EJM MR No.`,
            mr.jute_gate_entry_no AS `CO_MR_No`,
            mr.jute_mr_date AS `MR DATE`,
            s.supplier_name AS `Jute Supplier`,
            pm.supp_name AS `Party Name`,
            pb.address AS `Party Branch Address`,
            im.item_name AS `Item Quality`,
            li.accepted_weight AS `Weight (KG)`,
            mr.invoice_no AS `Invoice No`,
            DATE(mr.invoice_date) AS `Invoice Date`,
            mr.status_id AS `status_id_raw`,
            CASE mr.status_id
                WHEN 21 THEN 'Draft' WHEN 1 THEN 'Open'
                WHEN 13 THEN (CASE WHEN mr.branch_mr_no IS NULL AND mr.bill_pass_no IS NULL
                                   THEN 'Pending (Transfer)'
                                   ELSE 'Pending (Transfer) - reset needed' END)
                WHEN 20 THEN 'Pending Approval' WHEN 17 THEN 'Pending Approval'
                WHEN 3 THEN 'Approved' WHEN 4 THEN 'Rejected' WHEN 6 THEN 'Cancelled' WHEN 48 THEN 'Returned'
                ELSE CONCAT('Status-', mr.status_id)
            END AS `Status`,
            li.rate AS `MR Rate`,
            (COALESCE(li.accepted_weight, 0) * COALESCE(li.rate, 0) / 100) AS `Total Amount`,
            li.claim_rate AS `Claim Rate`,
            (COALESCE(li.accepted_weight, 0) * COALESCE(li.claim_rate, 0) / 100 + COALESCE(li.water_damage_amount, 0) - COALESCE(li.premium_amount, 0)) AS `Claim Amount`,
            ((COALESCE(li.accepted_weight, 0) * COALESCE(li.rate, 0) / 100) - (COALESCE(li.accepted_weight, 0) * COALESCE(li.claim_rate, 0) / 100 + COALESCE(li.water_damage_amount, 0) - COALESCE(li.premium_amount, 0))) AS `Net Total`,
            mr.challan_date AS `Challan Date`,
            wh.warehouse_name AS `Warehouse`,
            -- the MR header's own money (what the ERP shows and the P&L
            -- sums): after a finalize the net carries 194Q TDS and the
            -- roundoff, which the line-derived `Net Total` above does not
            mr.total_amount AS mr_total_amount,
            mr.claim_amount AS mr_claim_amount,
            mr.tds_amount AS mr_tds_amount,
            mr.roundoff AS mr_roundoff,
            mr.net_total AS mr_net_total,
            mr.invoice_amount AS mr_invoice_amount,
            -- markers of an earlier ERP approval on a Pending root (TKT-000439)
            mr.bill_pass_no AS mr_bill_pass_no,
            mr.bill_pass_complete AS mr_bill_pass_complete
        FROM jute_mr mr
        INNER JOIN branch_mst bm ON mr.branch_id = bm.branch_id
        INNER JOIN jute_mr_li li ON mr.jute_mr_id = li.jute_mr_id
            AND (li.active = 1 OR li.active IS NULL)
        LEFT JOIN jute_po p ON mr.po_id = p.jute_po_id
        LEFT JOIN jute_supplier_mst s ON mr.jute_supplier_id = s.supplier_id
        LEFT JOIN party_mst pm ON pm.party_id = mr.party_id AND pm.co_id = bm.co_id
        LEFT JOIN party_branch_mst pb ON pb.party_id = pm.party_id AND pb.party_mst_branch_id = mr.party_branch_id
        LEFT JOIN item_mst im ON li.actual_item_id = im.item_id
        LEFT JOIN warehouse_mst wh ON li.warehouse_id = wh.warehouse_id
        WHERE YEAR(mr.jute_gate_entry_date) = :year
        AND MONTH(mr.jute_gate_entry_date) = :month
        AND mr.transfer_mode = :transfer_mode
    """
    params = {"year": year, "month": month, "transfer_mode": transfer_mode}

    if company_id:
        query += " AND bm.co_id = :co_id"
        params["co_id"] = company_id

    if branch_id:
        query += " AND mr.branch_id = :branch_id"
        params["branch_id"] = branch_id
    
    query += " ORDER BY mr.jute_gate_entry_date DESC, mr.jute_gate_entry_no"

    return DatabaseConnection.execute_query(query, params)


def get_last_fresh_reset(jute_mr_id: int) -> Optional[dict]:
    """The latest 'Reset as fresh entry' of an MR from jt_change_log
    (detail decoded; keys detail / reason / created_date_time), or None --
    also when the log table does not exist."""
    import json
    try:
        df = DatabaseConnection.execute_query(
            """SELECT detail, reason, created_date_time FROM jt_change_log
               WHERE jute_mr_id = :id AND action = 'reset-fresh-entry'
               ORDER BY log_id DESC LIMIT 1""", {"id": int(jute_mr_id)})
    except Exception:
        return None
    if df is None or df.empty:
        return None
    row = df.iloc[0].to_dict()
    try:
        row["detail"] = json.loads(row.get("detail") or "{}")
    except (TypeError, ValueError):
        row["detail"] = {}
    return row


# A jute_mr_li row that is stock in the ERP's eyes (vw_jute_stock_outstanding,
# warehouse_stock_ops._assert_stock_line): active, and not removed at QC.
STOCK_LINE_SQL = ("(li.active = 1 OR li.active IS NULL) "
                  "AND (li.status IS NULL OR li.status NOT IN ('4', '6'))")


def get_available_lots(co_id: int, branch_id: int, year: int, month: int,
                       include_marked: bool = False) -> pd.DataFrame:
    """Transferable lots: Approved (status 3), available kg > 0, not feeding a
    live vertical chain. One row per jute_mr_li line. Available kg is
    balance-aware: LEAST(view balance, accepted_weight) — weight already issued
    to production is not movable. is_lot=1 marks app-created lines (provenance
    exists in jute_lot_src).

    Mode-0 lines only by default (src_jute_mr_id NULL keeps chain hops out);
    include_marked=True also lists mode-1 marked stock held here so it can be
    resold onward (its src_jute_mr_id is legitimately the direct parent).

    A soft-deleted line (active = 0, the ERP QC edit leaves its weights on
    the row) or a removed one (status 4 / 6) is not stock: the ERP stock view
    does not list it and save_marked_batch / create_lot refuse it, so it is
    not offered here either (it used to be, through the COALESCE fallback)."""
    # actual_weight > 0 keeps out legacy mode-1 lines (created before actual
    # fields were written) — reduce_amounts would reject them and poison the
    # whole batch save.
    marked_clause = (
        "OR (mr.transfer_mode = 1 AND COALESCE(li.actual_weight, 0) > 0)"
        if include_marked else ""
    )
    query = f"""
        SELECT
            mr.jute_mr_id,
            li.jute_mr_li_id,
            mr.branch_mr_no AS mr_no,
            mr.jute_mr_date AS mr_date,
            im.item_name AS quality,
            ROUND(LEAST(COALESCE(v.bal_weight, li.accepted_weight),
                        li.accepted_weight), 3) AS remaining_kg,
            -- post-claim stock rate (lot_helpers.net_rate): the ERP keeps
            -- rate gross and books claim_rate separately
            li.rate - COALESCE(li.claim_rate, 0) AS rate,
            wh.warehouse_name AS warehouse,
            CASE WHEN mr.transfer_mode = 1
                 -- marked stock: party_id is the SELLING company's party here;
                 -- the copied jute_supplier_id is the root gate supplier and
                 -- would mislabel who this was bought from
                 THEN COALESCE(pm.supp_name, s.supplier_name)
                 ELSE COALESCE(s.supplier_name, pm.supp_name)
            END AS party,
            EXISTS(
                SELECT 1 FROM jute_lot_src ls
                WHERE ls.new_jute_mr_li_id = li.jute_mr_li_id
            ) AS is_lot
        FROM jute_mr mr
        JOIN branch_mst bm ON bm.branch_id = mr.branch_id
        JOIN jute_mr_li li ON li.jute_mr_id = mr.jute_mr_id
        LEFT JOIN vw_jute_stock_outstanding v ON v.jute_mr_li_id = li.jute_mr_li_id
        LEFT JOIN item_mst im ON im.item_id = li.actual_item_id
        LEFT JOIN warehouse_mst wh ON wh.warehouse_id = li.warehouse_id
        LEFT JOIN jute_supplier_mst s ON s.supplier_id = mr.jute_supplier_id
        LEFT JOIN party_mst pm ON pm.party_id = mr.party_id AND pm.co_id = bm.co_id
        WHERE mr.status_id = 3
          AND ((mr.transfer_mode = 0 AND mr.src_jute_mr_id IS NULL)
               {marked_clause})
          AND {STOCK_LINE_SQL}
          AND LEAST(COALESCE(v.bal_weight, li.accepted_weight),
                    COALESCE(li.accepted_weight, 0)) > 0
          AND bm.co_id = :co_id
          AND mr.branch_id = :branch_id
          AND YEAR(mr.jute_gate_entry_date) = :year
          AND MONTH(mr.jute_gate_entry_date) = :month
          AND NOT EXISTS (
              SELECT 1 FROM jute_mr c
              WHERE c.src_jute_mr_id = mr.jute_mr_id
                AND c.transfer_mode = 0
                AND c.jute_mr_id <> mr.jute_mr_id
          )
        ORDER BY mr.jute_mr_date, mr.jute_mr_id, li.jute_mr_li_id
    """
    return DatabaseConnection.execute_query(
        query, {"co_id": co_id, "branch_id": branch_id, "year": year, "month": month}
    )


def get_quality_availability_summary(co_id: int, branch_id: int, year: int, month: int) -> pd.DataFrame:
    """Quality-wise availability: lot count, total kg, weighted-avg
    post-claim rate (rate - claim_rate). Same lines as get_available_lots."""
    query = f"""
        SELECT
            im.item_name AS quality,
            COUNT(*) AS lots,
            ROUND(SUM(LEAST(COALESCE(v.bal_weight, li.accepted_weight),
                            li.accepted_weight)), 2) AS total_kg,
            ROUND(SUM(LEAST(COALESCE(v.bal_weight, li.accepted_weight),
                            li.accepted_weight)
                      * (li.rate - COALESCE(li.claim_rate, 0)))
                  / NULLIF(SUM(LEAST(COALESCE(v.bal_weight, li.accepted_weight),
                                     li.accepted_weight)), 0), 2) AS avg_rate
        FROM jute_mr mr
        JOIN branch_mst bm ON bm.branch_id = mr.branch_id
        JOIN jute_mr_li li ON li.jute_mr_id = mr.jute_mr_id
        LEFT JOIN vw_jute_stock_outstanding v ON v.jute_mr_li_id = li.jute_mr_li_id
        LEFT JOIN item_mst im ON im.item_id = li.actual_item_id
        WHERE mr.transfer_mode = 0
          AND mr.status_id = 3
          AND mr.src_jute_mr_id IS NULL
          AND {STOCK_LINE_SQL}
          AND LEAST(COALESCE(v.bal_weight, li.accepted_weight),
                    COALESCE(li.accepted_weight, 0)) > 0
          AND bm.co_id = :co_id
          AND mr.branch_id = :branch_id
          AND YEAR(mr.jute_gate_entry_date) = :year
          AND MONTH(mr.jute_gate_entry_date) = :month
          AND NOT EXISTS (
              SELECT 1 FROM jute_mr c
              WHERE c.src_jute_mr_id = mr.jute_mr_id
                AND c.transfer_mode = 0
                AND c.jute_mr_id <> mr.jute_mr_id
          )
        GROUP BY im.item_name
        ORDER BY im.item_name
    """
    return DatabaseConnection.execute_query(
        query, {"co_id": co_id, "branch_id": branch_id, "year": year, "month": month}
    )


def get_marked_stock_with_balance(co_id: int, branch_id: int, year: int, month: int) -> pd.DataFrame:
    """Marked (mode-1) stock lines with remaining balance from the ERP stock
    view (bal_weight = actual_weight - issued). consumed=1 when balance <= 0.
    One row per line; value prices the REMAINING balance."""
    query = """
        SELECT
            mr.jute_mr_id,
            li.jute_mr_li_id,
            mr.branch_mr_no AS mr_no,
            mr.jute_mr_date AS mr_date,
            im.item_name AS quality,
            li.accepted_weight AS kg,
            ROUND(GREATEST(COALESCE(v.bal_weight, li.accepted_weight), 0), 3) AS balance_kg,
            li.rate AS rate,
            ROUND(GREATEST(COALESCE(v.bal_weight, li.accepted_weight), 0)
                  * COALESCE(li.rate, 0) / 100, 2) AS value,
            wh.warehouse_name AS godown,
            mr.src_jute_mr_id,
            (COALESCE(v.bal_weight, li.accepted_weight) <= 0) AS consumed,
            EXISTS(
                SELECT 1 FROM jute_mr c
                WHERE c.src_jute_mr_id = mr.jute_mr_id
                  AND c.transfer_mode = 1
                  AND c.jute_mr_id <> mr.jute_mr_id
            ) AS resold
        FROM jute_mr mr
        JOIN branch_mst bm ON bm.branch_id = mr.branch_id
        JOIN jute_mr_li li ON li.jute_mr_id = mr.jute_mr_id
        LEFT JOIN vw_jute_stock_outstanding v ON v.jute_mr_li_id = li.jute_mr_li_id
        LEFT JOIN item_mst im ON im.item_id = li.actual_item_id
        LEFT JOIN warehouse_mst wh ON wh.warehouse_id = li.warehouse_id
        WHERE mr.transfer_mode = 1
          AND mr.status_id = 3
          AND bm.co_id = :co_id
          AND mr.branch_id = :branch_id
          AND YEAR(mr.jute_gate_entry_date) = :year
          AND MONTH(mr.jute_gate_entry_date) = :month
        ORDER BY mr.jute_mr_date, mr.jute_mr_id, li.jute_mr_li_id
    """
    return DatabaseConnection.execute_query(
        query, {"co_id": co_id, "branch_id": branch_id, "year": year, "month": month}
    )


def get_lot_provenance(jute_mr_id: int) -> pd.DataFrame:
    """Walk jute_lot_src from a lot MR's lines back to gate-entry origins.

    depth 1 = direct source; deeper = re-lotted lots. Empty DataFrame if the
    MR is not a lot MR."""
    query = """
        WITH RECURSIVE prov AS (
            SELECT ls.new_jute_mr_li_id AS lot_li,
                   ls.src_jute_mr_li_id,
                   ls.qty_kg,
                   1 AS depth
            FROM jute_lot_src ls
            JOIN jute_mr_li li ON li.jute_mr_li_id = ls.new_jute_mr_li_id
            WHERE li.jute_mr_id = :mr_id
            UNION ALL
            SELECT p.lot_li, ls2.src_jute_mr_li_id, ls2.qty_kg, p.depth + 1
            FROM prov p
            JOIN jute_lot_src ls2 ON ls2.new_jute_mr_li_id = p.src_jute_mr_li_id
        )
        SELECT p.lot_li,
               p.src_jute_mr_li_id,
               p.qty_kg,
               p.depth,
               smr.jute_mr_id AS src_mr_id,
               smr.branch_mr_no AS src_mr_no,
               im.item_name AS quality
        FROM prov p
        JOIN jute_mr_li sli ON sli.jute_mr_li_id = p.src_jute_mr_li_id
        JOIN jute_mr smr ON smr.jute_mr_id = sli.jute_mr_id
        LEFT JOIN item_mst im ON im.item_id = sli.actual_item_id
        ORDER BY p.lot_li, p.depth, p.src_jute_mr_li_id
    """
    return DatabaseConnection.execute_query(query, {"mr_id": jute_mr_id})


def get_lot_line_provenance(jute_mr_li_id: int) -> pd.DataFrame:
    """Walk jute_lot_src from ONE app-created line back to gate-entry origins.

    Same walk as get_lot_provenance, seeded from a single line. Empty
    DataFrame if the line is not app-created."""
    query = """
        WITH RECURSIVE prov AS (
            SELECT ls.new_jute_mr_li_id AS lot_li,
                   ls.src_jute_mr_li_id,
                   ls.qty_kg,
                   1 AS depth
            FROM jute_lot_src ls
            WHERE ls.new_jute_mr_li_id = :li_id
            UNION ALL
            SELECT p.lot_li, ls2.src_jute_mr_li_id, ls2.qty_kg, p.depth + 1
            FROM prov p
            JOIN jute_lot_src ls2 ON ls2.new_jute_mr_li_id = p.src_jute_mr_li_id
        )
        SELECT p.src_jute_mr_li_id,
               p.qty_kg,
               p.depth,
               smr.jute_mr_id AS src_mr_id,
               smr.branch_mr_no AS src_mr_no,
               im.item_name AS quality
        FROM prov p
        JOIN jute_mr_li sli ON sli.jute_mr_li_id = p.src_jute_mr_li_id
        JOIN jute_mr smr ON smr.jute_mr_id = sli.jute_mr_id
        LEFT JOIN item_mst im ON im.item_id = sli.actual_item_id
        ORDER BY p.depth, p.src_jute_mr_li_id
    """
    return DatabaseConnection.execute_query(query, {"li_id": jute_mr_li_id})


def get_source_mr_full(jute_mr_id: int, conn=None) -> Optional[dict]:
    """Fetch complete jute_mr record + line items for copying during transfer.

    Args:
        jute_mr_id: Primary key of the source MR
        conn: Optional existing DB connection (for use inside a transaction)

    Returns:
        dict with all jute_mr columns and a 'line_items' list of dicts,
        or None if not found.
    """
    from sqlalchemy import text as sa_text

    if conn is not None:
        mr_row = conn.execute(
            sa_text("SELECT * FROM jute_mr WHERE jute_mr_id = :id"),
            {"id": jute_mr_id},
        ).fetchone()
        if not mr_row:
            return None
        mr_dict = dict(mr_row._mapping)

        li_rows = conn.execute(
            sa_text("SELECT * FROM jute_mr_li WHERE jute_mr_id = :id AND (active = 1 OR active IS NULL) ORDER BY jute_mr_li_id"),
            {"id": jute_mr_id},
        ).fetchall()
        mr_dict["line_items"] = [dict(r._mapping) for r in li_rows]
        return mr_dict

    mr_df = DatabaseConnection.execute_query(
        "SELECT * FROM jute_mr WHERE jute_mr_id = :id",
        {"id": jute_mr_id},
    )
    if mr_df is None or mr_df.empty:
        return None

    mr_dict = mr_df.iloc[0].to_dict()

    li_df = DatabaseConnection.execute_query(
        "SELECT * FROM jute_mr_li WHERE jute_mr_id = :id AND (active = 1 OR active IS NULL) ORDER BY jute_mr_li_id",
        {"id": jute_mr_id},
    )
    mr_dict["line_items"] = (
        li_df.to_dict("records") if li_df is not None and not li_df.empty else []
    )
    return mr_dict


def get_transfer_chain(root_mr_id: int) -> pd.DataFrame:
    """Fetch all transferred MRs for a given root MR, with company info.

    Returns DataFrame with columns: jute_mr_id, src_com_id, branch_id,
    jute_mr_date, challan_date, branch_mr_no, total_amount, claim_amount,
    tds_amount, roundoff, net_total (the header money as stored),
    owner_co_id, branch_name, co_name, co_prefix, branch_prefix, and the PO
    the step's MR is linked to (transfer_po_id / _no / _date / _weight /
    _value / _note; all NULL on chains saved before transfer POs existed --
    _note is jute_po.internal_note, which carries the transfer PO marker).
    Ordered by jute_mr_id ASC for chain reconstruction.
    """
    return DatabaseConnection.execute_query(
        """
        SELECT mr.jute_mr_id, mr.src_com_id, mr.branch_id, mr.jute_mr_date,
               mr.challan_date, mr.branch_mr_no, mr.total_amount, mr.claim_amount,
               mr.tds_amount, mr.roundoff, mr.net_total,
               bm.co_id AS owner_co_id, bm.branch_name,
               cm.co_name, cm.co_prefix, bm.branch_prefix,
               mr.po_id AS transfer_po_id, po.po_no AS transfer_po_no,
               po.po_date AS transfer_po_date, po.weight AS transfer_po_weight,
               po.jute_po_value AS transfer_po_value,
               po.internal_note AS transfer_po_note
        FROM jute_mr mr
        JOIN branch_mst bm ON mr.branch_id = bm.branch_id
        JOIN co_mst cm ON bm.co_id = cm.co_id
        LEFT JOIN jute_po po ON po.jute_po_id = mr.po_id
        WHERE mr.src_jute_mr_id = :root_id
        AND mr.transfer_mode = 0
        ORDER BY mr.jute_mr_id ASC
        """,
        {"root_id": root_mr_id},
    )


def get_original_po(root_mr_id: int) -> Optional[dict]:
    """The ERP purchase order a chain root was received on (jute_mr.po_id),
    with the prefixes needed to print its number. None when the MR has no PO.

    Keys: jute_po_id, po_no, po_date, co_prefix, branch_prefix."""
    df = DatabaseConnection.execute_query(
        """
        SELECT p.jute_po_id, p.po_no, p.po_date, cm.co_prefix, bm.branch_prefix
        FROM jute_mr mr
        JOIN jute_po p ON p.jute_po_id = mr.po_id
        JOIN branch_mst bm ON bm.branch_id = p.branch_id
        JOIN co_mst cm ON cm.co_id = bm.co_id
        WHERE mr.jute_mr_id = :id
        """,
        {"id": int(root_mr_id)},
    )
    if df is None or df.empty:
        return None
    return df.iloc[0].to_dict()


def get_transfer_chains_batch(mr_ids: list) -> dict:
    """Fetch transfer chains for multiple root MRs in one query.

    Returns:
        dict mapping src_jute_mr_id -> DataFrame of chain records.
        MR IDs with no chain are absent from the dict.
    """
    if not mr_ids:
        return {}
    placeholders = ",".join(str(int(mid)) for mid in mr_ids)
    df = DatabaseConnection.execute_query(f"""
        SELECT mr.jute_mr_id, mr.src_jute_mr_id, mr.src_com_id, mr.branch_id,
               mr.jute_mr_date, mr.challan_date, mr.branch_mr_no, mr.total_amount, mr.claim_amount, mr.net_total,
               bm.co_id AS owner_co_id, bm.branch_name,
               cm.co_name, cm.co_prefix
        FROM jute_mr mr
        JOIN branch_mst bm ON mr.branch_id = bm.branch_id
        JOIN co_mst cm ON bm.co_id = cm.co_id
        WHERE mr.src_jute_mr_id IN ({placeholders})
        AND mr.transfer_mode = 0
        ORDER BY mr.jute_mr_id ASC
    """)
    if df is None or df.empty:
        return {}
    return {int(mid): group for mid, group in df.groupby("src_jute_mr_id")}


# warehouse_mst.warehouse_type is ERP master data ('J' jute godown, 'S' store,
# ...). The app borrows it for its own 'MARKED' tag, so it may only ever flip
# a godown between its jute type and MARKED -- never blank it, never touch a
# godown whose tag is not changing.
JUTE_GODOWN_TYPE = "J"
MARKED_GODOWN_TYPE = "MARKED"
STORE_GODOWN_TYPE = "S"


def _godown_kind(df: pd.DataFrame) -> pd.Series:
    """warehouse_type as MySQL compares it: trimmed, case-insensitive ('j' is
    a jute godown too -- sls branch 87 has two typed that way), NULL -> ''."""
    return df['warehouse_type'].fillna('').astype(str).str.strip().str.upper()


def _branch_godowns(branch_id: int, kinds=None) -> dict:
    """{warehouse_id: label} of a branch's godowns, in the master's order,
    limited to the given warehouse types (all when None).

    The pages key their godown widgets by id, never by name: branch 87 has
    two godowns called LCPL_JUTE (244, 360), and a name-keyed map kept only
    one of them. A name two godowns of the branch share is shown with the id
    after it -- decided over the whole branch, so a godown keeps one label
    in every list it appears in."""
    df = load_warehouses()
    if df is None or df.empty:
        return {}
    # Explicit int cast to avoid numpy/pandas dtype mismatch from iterrows()
    branch = df[df['branch_id'] == int(branch_id)]
    names = branch['warehouse_name'].fillna('').astype(str).tolist()
    ids = [int(w) for w in branch['warehouse_id']]
    shared = {n for n in names if names.count(n) > 1}
    labels = {wid: (f"{name} (#{wid})" if name in shared else name)
              for wid, name in zip(ids, names)}
    if kinds is None:
        return labels
    keep = _godown_kind(branch).isin(list(kinds)).tolist()
    return {wid: labels[wid] for wid, ok in zip(ids, keep) if ok}


def get_warehouses_by_branch(branch_id: int) -> dict:
    """{warehouse_id: label} of every godown of a branch."""
    return _branch_godowns(branch_id)


def get_marked_warehouses_by_branch(branch_id: int) -> dict:
    """{warehouse_id: label} of the branch's godowns tagged as marked
    (warehouse_type 'MARKED', compared case-insensitively like MySQL)."""
    return _branch_godowns(branch_id, [MARKED_GODOWN_TYPE])


def get_markable_warehouses_by_branch(branch_id: int) -> dict:
    """{warehouse_id: label} of the godowns that may be tagged as marked:
    jute godowns ('J' / 'j'), those already marked, and untyped ones (blank /
    NULL -- the godowns an old tag save blanked were all 'J'). Store godowns
    ('S') and any other type are left out, because untagging gives a godown
    the jute type 'J' back."""
    return _branch_godowns(branch_id, ['', JUTE_GODOWN_TYPE, MARKED_GODOWN_TYPE])


def set_warehouse_marked(warehouse_id: int, marked: bool) -> int:
    """Tag a godown as marked, or give a marked godown back its jute type.

    Only a godown whose tag actually changes is written: tagging leaves an
    already-marked godown alone, untagging touches only a MARKED godown and
    restores 'J' (it used to write NULL -- and the page called this for every
    godown of the branch, blanking the ERP type of all of them).
    Returns the number of rows changed (0 or 1)."""
    if marked:
        return DatabaseConnection.execute_non_query(
            "UPDATE warehouse_mst SET warehouse_type = :t "
            "WHERE warehouse_id = :id AND NOT (warehouse_type <=> :t)",
            {"t": MARKED_GODOWN_TYPE, "id": int(warehouse_id)},
        )
    return DatabaseConnection.execute_non_query(
        "UPDATE warehouse_mst SET warehouse_type = :j "
        "WHERE warehouse_id = :id AND warehouse_type = :m",
        {"j": JUTE_GODOWN_TYPE, "m": MARKED_GODOWN_TYPE, "id": int(warehouse_id)},
    )


def get_invoice_details_by_mr_id(mr_id: int) -> Optional[dict]:
    """Fetch LC/contract fields from sales_invoice linked to an MR via sales_invoice_jute.

    Returns dict with consignment_no, consignment_date, contract_no, contract_date
    or None if no invoice found.
    """
    df = DatabaseConnection.execute_query(
        """SELECT si.consignment_no, si.consignment_date,
                  si.contract_no, si.contract_date
           FROM sales_invoice si
           JOIN sales_invoice_jute sij ON si.invoice_id = sij.invoice_id
           WHERE sij.mr_id = :mr_id
           LIMIT 1""",
        {"mr_id": mr_id},
    )
    if df is not None and not df.empty:
        return df.iloc[0].to_dict()
    return None


# ---------------------------------------------------------------------------
# Company P&L dashboard aggregations
# ---------------------------------------------------------------------------

def get_company_wise_purchases_by_month(fy_start, fy_end) -> pd.DataFrame:
    """Return per-(company, month) net purchase totals from jute_mr for a FY.

    Columns: co_id, co_name, month (1-12), net_purchases (float).
    """
    return DatabaseConnection.execute_query(
        """
        SELECT
            cm.co_id           AS co_id,
            cm.co_name         AS co_name,
            MONTH(mr.jute_mr_date) AS month,
            SUM(COALESCE(mr.net_total, 0)) AS net_purchases
        FROM jute_mr mr
        JOIN branch_mst bm ON mr.branch_id = bm.branch_id
        JOIN co_mst cm ON bm.co_id = cm.co_id
        WHERE mr.jute_mr_date BETWEEN :fy_start AND :fy_end
        GROUP BY cm.co_id, cm.co_name, MONTH(mr.jute_mr_date)
        """,
        {
            "fy_start": fy_start.strftime("%Y-%m-%d"),
            "fy_end": fy_end.strftime("%Y-%m-%d"),
        },
    )


def get_company_wise_sales_by_month(fy_start, fy_end) -> pd.DataFrame:
    """Return per-(company, month) net sales totals for raw-jute invoices in a FY.

    Sales are attributed to the SELLER (sales_invoice.branch_id -> co_id).
    Net sales = invoice_amount - COALESCE(sales_invoice_jute.claim_amount, 0).
    Filters: invoice_type = 5 (raw jute), active = 1.
    Columns: co_id, co_name, month (1-12), net_sales (float).
    """
    return DatabaseConnection.execute_query(
        """
        SELECT
            cm.co_id           AS co_id,
            cm.co_name         AS co_name,
            MONTH(si.invoice_date) AS month,
            SUM(COALESCE(si.invoice_amount, 0) - COALESCE(sij.claim_amount, 0)) AS net_sales
        FROM sales_invoice si
        JOIN branch_mst bm ON si.branch_id = bm.branch_id
        JOIN co_mst cm ON bm.co_id = cm.co_id
        LEFT JOIN sales_invoice_jute sij ON sij.invoice_id = si.invoice_id
        WHERE si.invoice_type = 5
          AND si.active = 1
          AND si.invoice_date BETWEEN :fy_start AND :fy_end
        GROUP BY cm.co_id, cm.co_name, MONTH(si.invoice_date)
        """,
        {
            "fy_start": fy_start.strftime("%Y-%m-%d"),
            "fy_end": fy_end.strftime("%Y-%m-%d"),
        },
    )


def get_company_wise_stock_as_of(as_of, transfer_mode=None) -> pd.DataFrame:
    """Per-company raw-jute stock value held AS OF a date -- the closing stock
    of that day -- from the ERP's per-line ledger evaluated with a date cutoff:

        balance(line, as_of) = actual_weight
                               - issued (jute_issue, status <> 4, issue_date <= as_of)
                               - sold   (approved raw-jute invoice lines that name
                                         the MR line, invoice_date <= as_of)

    which is vw_jute_stock_outstanding as it stood on `as_of`. Value = the
    balance, never below 0 and capped at accepted_weight (legacy lines have
    none -- then the receipt weight, i.e. no cap), x (rate - claim_rate) / 100
    -- the post-claim rate, as the old marked-stock arm priced it.

    Eligible MRs: jute_mr_date <= as_of (ANY financial year, so a lorry bought
    last year and still held counts) at any status the ERP's stock view keeps
    (not 4 Rejected / 6 Cancelled / 21 Draft / 48 Returned) -- the same net as
    the Purchases arm, which has no status filter, so a Pending lorry or a
    legacy status-1/17/24 MR is a purchase AND stock, never a bare cost. (The
    old unsold-stock arm wanted status 3.) The chain rules of
    the old unsold-stock arm are kept for mode-0 MRs: a hop whose root is at
    1 / 13 is not stock, nor is an MR sold whole by a HEADER-ONLY invoice
    dated <= as_of (sales_invoice_jute.mr_id names the MR and no line of the
    invoice names an MR line: chain hop invoices, legacy migrated sales). An
    invoice whose lines DO name MR lines is netted per line by `sold` instead
    -- an ERP sale of 9 lines out of 10 leaves the 10th in stock.
    Neither rule applies to a marked child (mode 1): its sales_invoice_jute
    row is the invoice that CREATED it and its src_jute_mr_id is its parent.

    transfer_mode: None = every MR, 0 = purchase / chain MRs, 1 = marked
    children. Opening stock of a FY = this on the day before fy_start;
    closing = on fy_end, or today inside the running FY.
    Columns: co_id, co_name, stock_value (float).
    """
    return DatabaseConnection.execute_query(
        f"""
        SELECT
            cm.co_id   AS co_id,
            cm.co_name AS co_name,
            COALESCE(SUM(
                LEAST(GREATEST(COALESCE(li.actual_weight, li.accepted_weight, 0)
                               - COALESCE(iss.wt, 0) - COALESCE(sold.wt, 0), 0),
                      COALESCE(li.accepted_weight, li.actual_weight, 0))
                * (COALESCE(li.rate, 0) - COALESCE(li.claim_rate, 0)) / 100
            ), 0) AS stock_value
        FROM jute_mr mr
        JOIN branch_mst bm ON mr.branch_id = bm.branch_id
        JOIN co_mst    cm ON bm.co_id = cm.co_id
        JOIN jute_mr_li li ON li.jute_mr_id = mr.jute_mr_id AND {STOCK_LINE_SQL}
        LEFT JOIN (
            SELECT ji.jute_mr_li_id AS jute_mr_li_id, SUM(ji.weight) AS wt
            FROM jute_issue ji
            WHERE ji.status_id <> 4 AND ji.issue_date <= :as_of
            GROUP BY ji.jute_mr_li_id
        ) iss ON iss.jute_mr_li_id = li.jute_mr_li_id
        LEFT JOIN (
            SELECT sid.jute_mr_li_id AS jute_mr_li_id,
                   SUM(COALESCE(NULLIF(sid.sales_weight, 0), sid.quantity, 0)) AS wt
            FROM sales_invoice_dtl sid
            JOIN sales_invoice s ON s.invoice_id = sid.invoice_id
            WHERE sid.jute_mr_li_id IS NOT NULL
              AND s.invoice_type = 5
              AND s.status_id = 3
              AND COALESCE(s.active, 1) = 1
              AND s.invoice_date <= :as_of
            GROUP BY sid.jute_mr_li_id
        ) sold ON sold.jute_mr_li_id = li.jute_mr_li_id
        LEFT JOIN (
            SELECT DISTINCT sij.mr_id AS mr_id
            FROM sales_invoice_jute sij
            JOIN sales_invoice si ON si.invoice_id = sij.invoice_id
            WHERE si.active = 1
              AND si.invoice_type = 5
              AND si.invoice_date <= :as_of
              AND NOT EXISTS (
                  SELECT 1
                  FROM sales_invoice_dtl sid
                  WHERE sid.invoice_id = si.invoice_id
                    AND sid.jute_mr_li_id IS NOT NULL
              )
        ) sold_whole ON sold_whole.mr_id = mr.jute_mr_id
        WHERE mr.jute_mr_date <= :as_of
          AND mr.status_id NOT IN (4, 6, 21, 48)
          AND (:transfer_mode IS NULL OR mr.transfer_mode = :transfer_mode)
          AND NOT EXISTS (
              SELECT 1
              FROM jute_mr root
              WHERE root.jute_mr_id = mr.src_jute_mr_id
                AND mr.transfer_mode = 0
                AND root.status_id IN (1, 13)
          )
          AND NOT (COALESCE(mr.transfer_mode, 0) = 0 AND sold_whole.mr_id IS NOT NULL)
        GROUP BY cm.co_id, cm.co_name
        """,
        {
            "as_of": as_of.strftime("%Y-%m-%d"),
            "transfer_mode": transfer_mode,
        },
    )
