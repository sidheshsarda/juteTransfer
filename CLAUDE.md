# JuteTransfer Development Guide

## Project Overview

**JuteTransfer** is a standalone Streamlit application — a customization built **only for the `sls` tenant** of the VoWERP3 ERP — that manages internal jute transfers between sls's own companies. It replaces an Excel-based workflow.

**Tech Stack:**
- Frontend: Streamlit + streamlit-aggrid
- Backend: Python 3.12+ with SQLAlchemy (raw SQL via `text()`), mysql-connector
- Database: MySQL — connects **directly** to the `sls` tenant DB (credentials in `.env`)
- Auth: the user's VoWERP e-mail + password (bcrypt, `sls.user_mst`) plus the app's own access list `jt_user_access` (roles `user` / `admin`) — `access.py` (no Streamlit), `auth.py` (login form, session `user_id` / `role`), `pages/users.py` (admins manage the list). Only an admin may change or remove what is saved: `access.require_admin(updated_by)` sits inside `delete_chain_from_step`, `delete_marked_move` and `set_access`, and the pages hide those buttons from users. `.env`: `JT_ADMIN_EMAILS` (always-admin bootstrap list), `JT_LEGACY_LOGIN=1` (transition only: old shared logins work and the guard is permissive). Table: `scripts/migrate_jt_user_access.py` (dry-run by default)

## Ecosystem & Scope (READ FIRST)

Three sibling repos work in tandem:

| Repo | Role | Editable here? |
|------|------|----------------|
| `../vowerp3be` | ERP backend (FastAPI) — owns jute procurement (PO → Gate Entry → MI → MR → Bill Pass) | **NO — context only** |
| `../vowerp3ui` | ERP frontend (Next.js) — portal pages incl. jute purchase + sales | **NO — context only** |
| `juteTransfer` (this repo) | sls-only inter-company transfer app | **YES** |

**Hard scope rule: changes are made only in this repo and only against the `sls` tenant database. Never touch other tenants, vowconsole3, or the vowerp3be/vowerp3ui codebases.**

Full process explanation + evidence: **`docs/TRANSFER_PROCESS_UNDERSTANDING.md`** (canonical companion to this file).

### Database integration facts

- This app bypasses the VoWERP API/auth/tenancy entirely — raw SQL reads/writes into the shared `sls` DB.
- Shared tables: `jute_mr`, `jute_mr_li`, `sales_invoice(+_dtl)`, `sales_invoice_jute(+_dtl)`, `warehouse_mst`, `co_mst`, `branch_mst`, `party_mst`, `party_branch_mst`, `item_mst`, `item_grp_mst`, `status_mst`.
- **juteTransfer-only columns** on `jute_mr`: `src_jute_mr_id`, `transfer_mode` (and the write-path of `src_com_id`). They exist in the sls DB but are absent from vowerp3be's ORM and migrations — treat them as **sls-only**; never assume them on other tenants.
- **juteTransfer-only table** `jute_lot_src` (`lot_src_id, new_jute_mr_li_id, src_jute_mr_li_id, qty_kg, actual_qty_delta, actual_weight_delta, created_by, created_date_time`) — line-level provenance for every app-created line (in-place lot lines, legacy lot-MR lines, and marked child lines), sls-only, created by `scripts/migrate_jute_lot_src.py`.
- `jute_mr.status_id` semantics (owner ruling 2026-09-03, decisions D1/D3): `1` Open, `13` Pending = the ERP hand-off state — **a NEW chain may only start from a root at 13** (`save_transfer_step` preflight; the overview grid shows Status inline and lists Approved rows for reference only), `3` Approved (finalize writes 3 on the root), `48` Returned (lorry sent back, never transferable). Un-finalize and delete-whole-chain both return the root to **13** (never 0, never 1). The ERP freezes a root and refuses Reject/Cancel/Reopen while chain children exist (`src_jute_mr_id` points at it) — roll back here first.
- Gate-entry root MRs are created by VoWERP, never by this app — and since 2026-08-04 the app creates **no mode-0 MRs at all**: lot split/merge edits `jute_mr_li` lines IN PLACE inside existing MRs, traceable via `jute_lot_src`. Legacy app-created **lot MRs** (pre-2026-08-04: `transfer_mode=0`, `status_id=3`, `src_jute_mr_id` NULL) may still exist in the sls DB; their lines carry provenance and per-line undo removes the empty header when the last line goes.
- Legacy caveat: ~10.8k historic `jute_mr` rows carry migration-era `src_com_id` values that do NOT match live `co_mst.co_id` — never key logic on `src_com_id` alone; chain queries must keep filtering on `src_jute_mr_id`.

## The Two Transfer Types

Both live on `jute_mr` and are kept disjoint by `jute_mr.transfer_mode`:

| | **Type 1 — Vertical Transfer Chain** | **Type 2 — Marked Warehouse Stock** |
|---|---|---|
| `transfer_mode` | 0 | 1 |
| Status | **Built, tested, working** | **Built:** lot management (split/merge of `jute_mr_li` lines in place — no new MRs), batch transfer with common % change, balance-based consumption via `vw_jute_stock_outstanding` (ERP issue entries reduce balance; consumed = balance ≤ 0) |
| Shape | Circular: gate entry at Co A → sold B → C → … → back to A; % markup per hop; manual finalize | One-shot: partial qty of a purchased line moved to a MARKED godown at another company; stays there until sold |
| Per hop | New `jute_mr`+`jute_mr_li` at buyer + Raw-Jute `sales_invoice` (`invoice_type=5`); final hop UPDATEs the root in place | Single child `jute_mr`+`jute_mr_li` **+ seller Raw-Jute `sales_invoice` (`invoice_type=5`) at the source branch**; no chain, no return leg |
| `src_jute_mr_id` | Always the chain ROOT (star topology); hops linked via `src_com_id` | The DIRECT parent MR (different semantics!) |
| Tracking | Full chain reconstruction + rate cascade | No chain to reconstruct; the transfer itself books the inter-company sale (invoice created at move time, source recorded via `src_jute_mr_id`); the *onward* sale/consumption at the target still happens in the ERP (issue entries reduce the `vw_jute_stock_outstanding` balance) |
| UI | `pages/new_transfer_chain.py` (sole chain editor) | `pages/warehouse_stock.py` |
| Ops | `transfer.py` | `warehouse_stock_ops.py` + `lot_ops.py` |

Mutual exclusion is enforced in code: a line feeding a live chain can't be mark-moved and vice versa.

### Type 1 core logic

- Chain reconstruction: `get_transfer_chain` filters `src_jute_mr_id = root AND transfer_mode = 0`; `_reconstruct_chain` walks `src_com_id` as a received-from linked list from the root company.
- Rates cascade multiplicatively hop-to-hop (`_cascade_rate`: round at kg level each hop, ×100 back to quintal).
- **Claims never cascade** — every step's `claim_amount` is the flat sum of the original per-line claims. (Older phrasing "claim breaks" in this file was misleading; no such flag exists.)
- Finalization = buyer's company+branch equals root's → `_update_original_mr` UPDATEs the root row in place (no new row). `revert_original_mr` undoes it.
- **Finalized = Approved (3) + `branch_mr_no` + chain hops** (`jute_mr_chain_helpers.is_chain_finalized`). An MR No. alone proves nothing: VoWERP's Reopen keeps `branch_mr_no`, so a lorry approved by mistake, reopened and set to Pending still carries it (TKT-000439). Such a root gets a **"Reset as fresh entry"** panel on the chain page (`transfer.plan_fresh_entry_reset` / `reset_root_as_fresh`, admins only, reason + tick): clears MR No., bill pass no. / date / complete flag, a non-zero 194Q TDS and a leftover Final PO; lines, party, dates, supplier invoice fields and hops stay; refused on a live JUTE_BILLPASS voucher or a non-Pending root. The old numbers go to `jt_freed_no` (finalize takes them back when the date fits) and the change, old values included, to `jt_change_log` (`reset-fresh-entry`); the lorry then shows "Reset as fresh entry on …: earlier MR No. N cleared". Step 1 is refused while the root carries an MR No.
- Deletion from a middle step cascades downstream (MR + line items + both linked invoices per hop). The whole cascade (and un-finalize) runs in ONE transaction with the root row locked; a finalized chain is always reverted, also when deleting from step 1. Un-finalize puts back the root's party / party branch / MR date (exactly from the Final PO's marker, else derived by name from step 1).
- `save_transfer_step` locks the root row first and refuses a second step 1, any step after finalize, and a step that does not continue the chain's newest hop (stale tab / double save). Posted hop rates use exact Decimal (`jute_mr_chain_helpers.hop_rate`) = the screen's `_cascade_rate`. Finalize / un-finalize write the root's money exactly as the ERP does (`transfer._erp_recompute_money` mirrors vowerp3be `recompute_mr_money`, incl. 194Q TDS; TDS 0 on un-finalize). **194Q rule (TKT-000344, 2026-11-23):** the Rs 50 lakh count and the TDS base are MR value NET of claims (`total_amount - claim_amount`, `transfer.erp_mr_tds_value` / `_ERP_MR_TDS_VALUE_SQL` = vowerp3be `mr_tds_value` / `MR_TDS_VALUE_SQL`), a hop netted by its own flat header claim, and the TDS is whole rupees, half up (`_erp_tds_amount`); never sum `total_amount` alone for a TDS purpose. Rows stored before this keep their old (gross, paise) TDS until re-derived (ERP `scripts/tkt344_tds_net_of_claims_recompute.py`, a bill pass save, a date edit here, or `repair_transfer_data.py --only hop-tds`). Deletes go by primary key after a plain read (`database.select_ids` / `delete_by_ids`) — never a DELETE filtered on an unindexed column (whole-table locks).

### Seller invoice number (ERP TKT-000378, owner ruling 2026-12-01)

GST allows an invoice number 16 characters. An invoice dated **on or after 1 Nov 2026** (every company) prints as `<co>[/<branch>]/<yyyy>/<n>` (`ACPL/2627/30`); older ones keep `<co>[/<branch>]/SI/<yy-yy>/<n>` (`ACPL/SI/26-27/30`). `transfer._format_sales_invoice_no` (used by the hop invoice and the marked-move invoice) builds the text this app stores in `jute_mr.invoice_no`; `transfer.SALES_INVOICE_SHORT_NO_FROM` must equal the ERP's (`vowerp3be/src/sales/invoiceNumber.py`; `tests/test_sales_invoice_no.py` checks it when the ERP repo sits beside this one). The ERP never stores the text (it formats `sales_invoice.invoice_no` on display), so only this app's stored copies can lag: rows stamped by the older code for invoices of November 2026 still read `X/SI/26-27/N` until `vowerp3be/scripts/tkt378_restamp_stored_invoice_numbers.py --only jute-mr` rewrites them (dry-run by default; owner's OK first). Nothing in this app parses the text; the ERP's raw-jute Tally export matches the buyer's MR on either shape. The start date is the first of a month on purpose: edit mode moves a date only inside its month and never rewrites the stored number.

### MR date order (owner rule 2026-11-17)

A new MR number may not be dated before the latest MR already numbered at that **branch in that financial year** (the same day is fine), nor after today. "Numbered" = `branch_mr_no` set and status not Rejected / Cancelled / Drafted / Returned (4, 6, 21, 48) — the ERP's own approvals count. Checked by `transfer.enforce_mr_date` inside the save's transaction, under the save lock, just before the number is taken: hop save and finalize (`save_transfer_step`) and marked moves at the target branch (`save_marked_batch`). The pure rule is `jute_mr_chain_helpers.mr_date_problem`. Existing out-of-order MRs are left alone (only new saves are checked). An **admin** may save an out-of-order date with a reason (`date_override_reason`; "Date override (admin)" box on both pages): the exception is written to `jt_change_log` (`audit.py`, `scripts/migrate_jt_change_log.py`) in the same transaction, and is refused when it cannot be logged. The ERP itself has no such check at MR approval, so a mill branch can still go out of order from the ERP side.

### Chain date rule and default date (owner rules 2026-11-17)

An MR is never dated before where the lorry came from: the first transfer not before the root's **gate entry date**, every later transfer (and the return to the mill) not before the **previous transfer's MR date**; a marked move not before its source MR's date. The same day is fine. `jute_mr_chain_helpers.received_date_problem`, raised as `transfer.ChainDateError` in `save_transfer_step` and `save_marked_batch` — no override. Edit mode keeps a re-dated step between where it came from and where it went next. A **new step's date box starts on that date** (previous transfer, else gate entry — `default_step_date`; it used to be today) and the marked-move date on the latest MR date of the lots picked; the user can still change it.

### Edit mode (owner ruling 2026-11-17) — `edit_ops.py`

A saved step or marked move is corrected **in place**: ids and every number (MR, gate entry, bill pass, invoice, challan, PO) stay. Before this a correction meant delete + save again, which hands out new numbers at the top of each series. `edit_chain_step(root, step_mr_id, …)` (step_mr_id = root → the finalized mill MR) and `edit_marked_move(child_mr_id, …)`; admins only, reason required, every edit logged to `jt_change_log` (old and new values) in the same transaction. UI: "Edit this step (admin)" on a saved step card, "Edit MR n (admin)" on the Marked Stock tab.
- **Editable today — nothing that changes money:** the **MR date** (MR date + bill pass date, gate entry date too on a hop / marked child but never on the mill MR; the invoice booked for that step — `sales_invoice_jute.mr_id` = the previous hop, i.e. the seller; the step's Forwarding / Final PO date; and the MR's 194Q TDS when the new date moves it in the party's sequence — only TDS, roundoff and net are rewritten, from the stored total and claim) and the **godown** on the MR's lines (hops and marked children; the mill's godown belongs to the ERP; refused once the ERP has issued from the lines).
- **Date limits:** same calendar month as the old date (the challan number carries the month, every series the year — another month is another number: delete and save again), not after today, and inside the window set by the neighbouring MR numbers of the branch (`jute_mr_chain_helpers.edit_date_problem`) unless the admin ticks "out of order".
- **Not built yet:** editing the % / rates (needs the cascade re-run through later hops, invoices, POs, the finalized root and draft issue values; the hop % is not stored, only back-calculated from totals), LC fields, and a change of company (number must change: the freed-number slot, step 4).

### Freed-number slots (owner ruling 2026-11-17) — `freed.py`

Every number is MAX+1 of its series, so a number freed in the middle (a hop deleted because the lorry belonged at another company, a chain un-finalized) used to stay a gap while the re-save took a new top number. Now a delete remembers what it frees in `jt_freed_no` (`_free_mr_numbers` before a hop / marked child is deleted and before un-finalize clears the mill's numbers; `_delete_invoice` for the invoice number), and the numbering helpers (`_get_next_mr_number_in_txn`, `_get_next_gate_entry_no`, `_get_next_bill_pass_no_in_txn`, `_get_next_invoice_no`) hand a freed number out first **when the new document's date fits**: the number is still unused, below the series' top, and the date lies between the latest date among lower numbers and the earliest among higher ones — so re-use never breaks the date order. A number freed at the top of a series gets no slot (MAX+1 reuses it). `enforce_mr_date` lets a date through when such an MR slot is waiting. Series = branch + FY: `mr`, `gate`, `billpass`, `invoice`; PO and challan numbers are not covered. Each helper must be called once per document (a second call would burn the slot): the final step numbers the mill MR once and passes it to `_update_original_mr(mr_no=…)`. Without the table (`scripts/migrate_jt_freed_no.py`, dry-run by default) the app numbers exactly as before.

### Payment Tracker (2026-11-19) — `pages/payment_tracker.py`

Replaces the 'Entry sheet' of the owner's payments workbook: one row per **supplier bill** with the gate-entry company (the root's mill), the step-1 company, the bill and what is paid / pending. Shaping in `payment_tracker_helpers.py` (pure), reads in `payment_queries.py`, VoW calls in `vow_api.py`.
- **A bill** = the step-1 MR of a chain (first hop by id of its root), or a mill MR that was never transferred; status 3, `transfer_mode` 0. Roots with a chain, later hops and marked children are inter-company, not bills. Bill amount = `jute_mr.net_total` (after TDS). Terms = `jute_mr.payment_terms_days` (the root's when the step-1 MR has none); due = `payment_due_date`, else MR date + terms. No backfill: blank until the ERP fills the column.
- **Paid / pending come from VoW accounts, read-only:** the bill's live `acc_voucher` (`source_doc_type='JUTE_BILLPASS'`, `source_doc_id` = jute_mr_id) → its NEW `acc_bill_ref` (`pending_amount` drops only when a payment is approved). Settlements on unapproved payment vouchers (status 21 / 1 / 20) show as **Proposed**. A bill accounts has not posted (company not activated / not synced) is 'Not in accounts', fully pending. Accounting is live only for some companies (pilot: AVPL 67, ACPL 65, SCPL 81).
- **Opening bills** (owed at the start of accounts, entered bill-wise in VoW Accounting > Opening Bills) are NEW refs on approved `OPENING_RECON` journals; one entered against an old MR carries `acc_bill_ref.src_doc_type='JUTE_MR'` + `src_doc_id`. They are listed first, marked 'Opening'; the query is skipped quietly on a database without those columns. Opening bills are payable from the tracker like current ones (by their bill reference). A ref dated on/after `ACCOUNTS_START` (a bulk import) is labelled 'Imported' instead of 'Opening' (the 'Opening / imported only' checkbox covers both); `merge_rows` drops an MR's 'Not in accounts' row when such a ref names that MR (`jute_mr_id`) and the MR has no own JUTE_BILLPASS ref, and keeps both rows when the MR is posted (the ref is then an adjustment).
- **Party payment hold (set in VoW):** `acc_ledger.payment_hold` / `payment_hold_note` (one party ledger per company + party). `load_bills` returns `holds` (co_id, party_id, note; empty when the columns are not on the database yet — the read is try/fallback). Rows get an 'On hold' column (note, or 'Yes') after Status plus a hidden `on_hold`; a ticked held bill is refused by `selection_problem`; page checkbox 'Hide on-hold' and a caption with the held count / amount; the pay popup also errors and blocks saving when VoW's live row says `on_hold`.
- **Payments are never written by this app.** An admin ticks bills of ONE step-1 company and ONE supplier (`selection_problem`), the popup collects what VoW's Pay Bills form asks (branch, date, bank / cash ledger, pay mode, UTR / cheque, amount per bill keyed by `acc_bill_ref_id`, narration; a 'Bill' column says Current / Opening) and `vow_api.create_payment` posts it to VoW's integration API `/api/integration/jute_payments` (vowerp3be `docs/integration/jute_payments_api.md`; headers `X-Integration-Key`, `X-Tenant`; answers wrapped as `{"data": …}`), which calls VoW's own payment function and leaves a Draft voucher for accounts to approve. `.env`: `JT_VOW_API_URL`, `JT_VOW_API_KEY` (= VoW's `VOW_INTEGRATION_KEY`), `JT_VOW_TENANT` (default sls); without URL and key the page is read-only. Each payment item is `{acc_bill_ref_id, amount}`; `GET /bills` lists every open bill of the supplier (BILLPASS and OPENING) with `acc_bill_ref_id`, `jute_mr_id` (may be null), `allocatable_amount`, `on_hold`, `hold_note`, `source`. Create is not idempotent on VoW's side: the popup re-reads what is already proposed on each bill every time it opens.

### Payment Summary (2026-11-24) — `pages/payment_summary.py`

Spec `docs/superpowers/specs/2026-11-24-payment-summary-design.md`. Sidebar "Payment Summary", right after Payment Tracker. The tracker's bills (`payment_tracker_helpers.tracker_rows`, all years) summed per **jute supplier** (`jute_supplier_mst`, the broker; not `party_mst`): pending, on hold, free to pay, on-account advances, month-year columns (FY columns before the chosen "Month-wise from"), days pending, a company-wise sheet and the bills. Three tabs: Supplier dues, Company-wise, Others → supplier. Read-only on accounts and MRs; Excel (needs `openpyxl`) + CSV downloads.
- **Days are notional.** Payments are pooled per supplier across all companies and set against the oldest bills first (`payment_summary_helpers.fifo_position`); that only yields "pending from" / "cleared till" / days. Nothing is re-applied or saved; the month columns show each bill's own pending in its bill month, as in accounts. "Days Pending" leaves bills of held parties out, "Days Incl. Hold" counts them.
- **'others' matching:** many MRs carry jute supplier `others`. A party is grouped under a real supplier only from the MR itself, an exact sheet-name match on opening rows, or the owner's confirmation in table `jt_party_supplier_map` (sls only; `party_id` PK, `jute_supplier_id` NULL = confirmed "stays in others"). Tab 3 lists the suggestions, one row per party NAME + sheet name (`group_suggestions`: `party_mst` has one record per company for the same party, and one answer is saved for every record of the row; a party the sheet books under two names, e.g. S.S. Rungta as 'rungta' / 'ss rungta adpl', stays on separate rows). A suggestion comes from the sheet's name for the party (`acc_bill_ref.origin_note`, `match_master`), else the party's own name being in the master, else its MR history; only an admin can confirm (`supplier_map.save_map`, admin-checked, one transaction; no audit row, as `audit.log` refuses the change when `jt_change_log` is absent). Without the table the list is read-only. Create it with `python -m scripts.migrate_jt_party_supplier_map --apply` (dry run by default; owner's OK first).
- New modules: `payment_summary_helpers.py` (pure), `supplier_map.py`, `pages/payment_summary.py`; `payment_queries.load_summary_extras()` (master, on-account refs, party history, confirmed map). `ACCOUNTS_START` now lives in `payment_tracker_helpers`.

### Transfer POs (2026-10-01 — spec `docs/superpowers/specs/2026-10-01-transfer-po-design.md`)

Every chain transfer also writes ERP purchase orders (`jute_po` + `jute_po_li` + one `jute_po_status_log` row), in the same transaction as the step:
- **Forwarding PO** with every hop MR (hop's branch and party; linked via `jute_mr.po_id` / `jute_mr_li.jute_po_li_id`), and a **Final PO** at the mill when the chain is finalized (root's party after finalize; NOT linked from the root, which keeps its original ERP PO).
- One PO per lorry, one line per active MR line, rate rounded to the nearest ₹50 (PO only), `vehicle_quantity` 1, credit terms only on the first hop's PO. **Quantity (owner rule 2026-10-24): what the Original PO ordered for ONE lorry** — the capacity of the Original PO's lorry type (`jute_lorry_mst.weight` qtl × 100), written in the ERP's percentage mode (`vehicle_type_id` = the Original PO's, each line's `percentage` = its share of the MR's accepted weight, 2 dp summing to 100; `quantity` = the informational whole-unit count the ERP derives), so a 2-lorry Original PO of 20 MT gives each lorry's transfer POs 10 MT — never the lorry's weighed kg. Without an Original PO lorry type: the old rule, received weight in whole bales (150 kg) / loose units (48 kg), `percentage` NULL, no lorry type. `po_helpers.lorry_kg` / `split_percentages` / `build_po_lines(lorry_kg=…)`.
- Inserted CLOSED (`status_id = 5`, `close_type = 'TRANSFER'`) so the ERP never offers them at QC or lists them as outstanding; `close_remark` explains the PO in words.
- Identified by a marker in `jute_po.internal_note`: `JT|FORWARD|root=…|mr=…|srcpo=…|` / `JT|FINAL|root=…|mr=…|srcpo=…|orig=<party>/<branch>/<mr date>|` (`po_helpers.build_marker` / `parse_marker`). Only a PO whose marker names the MR is ever deleted, and never while another MR is linked to it.
- Code: `po_helpers.py` (pure math + marker), `po_ops.py` (`plan_*` read-only / `create_*` / `delete_*`, caller's transaction), `po_queries.py` (reads), `pages/po_tracker.py` + `po_tracker_helpers.py` (read-only PO Tracker page). Kill switch: env `JT_TRANSFER_PO=0` (default in `po_ops._ENABLED_DEFAULT`). The tracker reconciles each PO line against its share of the ordered lorry (`reconcile(lorry_kg=…)`, `expected_kg`), so the PO-vs-MR difference reads "ordered vs received kg"; a transfer PO still in the pre-2026-10-24 shape (the pilot's two, root 28052) shows as **Check** until `scripts/repair_transfer_data.py --only po-lorry-quantity` rewrites it in place (header + lines; number, id, date, party, marker, links kept; dry-run by default).
- Existing chains: `scripts/backfill_transfer_pos.py` (dry-run by default; writes need `--apply` + ONE scope `--all` / `--root N` / `--limit N` + `--expect N`; stops at the first failed PO or duplicate number; exit 0 only when all planned POs exist and the after-run check is clean; `--undo <log>`). Damaged rows from the fixed bugs: `scripts/repair_transfer_data.py` (dry-run by default; writes need `--apply --only <repair> --expect N`; the plan is printed and logged before the first write). Its `finalized-net` repair counts 194Q TDS in MR-date order (`_erp_money(cumulative_previous=…)`): a recompute today would count every later MR too. Both write production — owner's OK first. Dry-runs plan in a `START TRANSACTION READ ONLY` transaction — never `SET SESSION ... READ ONLY` (it sticks to the pooled connection).
- **Where this code runs:** the staff's daily copy of the app is on another server (`srv1836306.hstgr.cloud`) and runs what is merged to `main`; this VM only serves the owner's preview (port 8501). Code that is not deployed there does not exist for the staff, and the old code there never deletes a transfer PO — so: deploy first (PO creation OFF), then backfill, then switch ON, then repairs (spec, "Rollout order").

### Type 2 core logic (as built)

- Godowns tagged via `warehouse_mst.warehouse_type = 'MARKED'` (`queries.set_warehouse_marked`). That column is ERP master data ('J' jute godown, 'S' store …): tagging writes only godowns whose tag changes, untagging restores 'J', store godowns are not offered (it used to blank the type of every godown of the branch). Types compare case-insensitively (as MySQL does), and the godown lookups in `queries.py` return `{warehouse_id: label}` — the pages key every godown widget by id, because a branch can have two godowns of one name (sls branch 87: `LCPL_JUTE` 244 and 360).
- `save_marked_batch` (the only move entry point; there is no single-lot `save_marked_move` any more): per source MR INSERTs one child MR (`transfer_mode=1`) at the target branch/godown with the moved kg at a possibly different rate, and books one seller Raw-Jute `sales_invoice` at the source branch (buyer = target company's party, auto-created if missing), stamps the child MR with invoice no/date/amount, and links via `sales_invoice_jute.mr_id` = child MR id (deletion linkage — different semantics from Type 1's hop linkage). **Since 2026-10-03 a move does not change the source line or its MR header**: the stock-out is the invoice line, which names the source MR line (`sales_invoice_dtl.jute_mr_li_id`), so the ERP stock view `vw_jute_stock_outstanding` nets the moved kg off that line's balance by itself. `delete_marked_move` deletes the invoice (the balance comes back) and the child; moves written by the older code (which drained the source row) are still undone by restoring the source from `jute_lot_src`'s deltas until `scripts/repair_transfer_data.py marked-stock` converts them.
- P&L counts marked stock as part of the as-of stock (`get_company_wise_stock_as_of(as_of, transfer_mode=1)` is the marked grid).
- **Resale (2026-08-04):** marked stock held at a company can be resold onward — `get_available_lots(include_marked=True)` lists mode-1 lines on the Transfer tab and `save_marked_batch` accepts mode-1 sources. Each hop creates a new mode-1 child MR + seller invoice at the current holder's branch; `src_jute_mr_id` = direct parent per hop; `delete_marked_move` enforces leaf-first undo. Split/merge (lot ops) remain mode-0 only, so resale always moves a line's full remaining balance.

### P&L dashboard (`pages/company_pl_dashboard.py`)

Per company per FY month: Purchases = SUM(`jute_mr.net_total`); Sales = SUM(invoice − claim) of `invoice_type=5` invoices by seller branch; **Adjusted P&L = Sales − Purchases − Opening stock + Closing stock** (2026-10-23; before that there was no opening term and "stock" was only the FY's own unsold MRs).

Stock = `queries.get_company_wise_stock_as_of(as_of, transfer_mode=None)`: the ERP stock view (`vw_jute_stock_outstanding`) evaluated on a date — per active line, `actual_weight − jute_issue (status ≠ 4, issue_date ≤ as_of) − line-linked approved raw-jute sales (invoice_date ≤ as_of)`, never below 0, capped at `accepted_weight` (legacy lines have none → no cap), × (rate − claim_rate)/100 — over MRs dated ≤ as_of (any FY) at any status the view keeps (not 4/6/21/48; same net as Purchases, which has no status filter). Mode-0 rules kept from the old arm: a hop whose root is at 1/13 is not stock; an MR named by a **header-only** `sales_invoice_jute` invoice dated ≤ as_of (hop invoices, legacy whole-MR sales — no `sales_invoice_dtl.jute_mr_li_id`) is sold whole; a line-linked invoice nets per line instead. Opening = day before fy_start, Closing = fy_end or today. Issues exist only at Empire (br 29) and Limelight (br 87); the trading companies' pre-Apr-2026 lines are mostly legacy residue that sits in both Opening and Closing (P&L-neutral, Stock grid inflated) until zeroed br-29 style.

## Architecture

### Module Organization

```
src/jutetransfer/
├── pages/
│   ├── new_transfer_chain.py         # Type 1: vertical chain page (sole chain-editing UI)
│   ├── warehouse_stock.py            # Type 2: marked-godown stock page
│   ├── payment_summary.py            # Payment Summary: dues per jute supplier (read-only except the party list)
│   ├── po_tracker.py                 # PO Tracker: Original / Forwarding / Final PO per lorry (read-only)
│   ├── company_pl_dashboard.py       # Company P&L dashboard
│   ├── schema_viewer.py              # Schema browser (dev tool)
│   └── __init__.py
├── jute_mr_chain_helpers.py          # Pure Python chain math (no Streamlit/DB imports)
├── lot_helpers.py                    # Pure lot math (no Streamlit/DB imports)
├── transfer.py                       # Type 1 DB writes: save/delete/finalize/revert
├── po_helpers.py                     # Pure transfer-PO math + provenance marker (no Streamlit/DB imports)
├── po_ops.py                         # Transfer PO writes (plan/create/delete), caller's transaction
├── po_queries.py                     # Transfer PO reads (step cards, PO Tracker)
├── po_tracker_helpers.py             # Pure PO Tracker shaping (status model, reconciliation, CSV)
├── warehouse_stock_ops.py            # Type 2 DB writes: save/delete marked moves
├── lot_ops.py                        # In-place lot split/merge on jute_mr_li (provenance + per-line undo)
├── queries.py                        # All read queries + P&L aggregations
├── models.py                         # ORM mirror of sls tables (reference only — queries use raw SQL)
├── database.py                       # Cached engine, execute helpers, get_transaction()
├── config.py                         # .env-driven DB config
├── access.py                         # Who may log in / who is admin; require_admin guard for the ops (no Streamlit)
├── audit.py                          # jt_change_log: admin exceptions (date overrides), caller's transaction
├── payment_tracker_helpers.py        # Payment Tracker: pure shaping (what a bill is, statuses, payment request)
├── payment_queries.py                # Payment Tracker reads (jute_mr + acc_* bill refs, read-only)
├── payment_summary_helpers.py        # Payment Summary: pure supplier grouping, notional oldest-first days, period matrix
├── supplier_map.py                   # jt_party_supplier_map: confirmed party -> jute supplier (admin writes)
├── vow_api.py                        # Client for VoW's jute-payments integration API (no accounting writes here)
├── freed.py                          # jt_freed_no: numbers freed by a delete, re-used when the date fits
├── edit_ops.py                       # Edit mode: saved step / marked move changed in place (date, godown), logged
├── auth.py                           # Login form + session (VoWERP e-mail/password via access.py)
├── schemas.py                        # Schema introspection cache (schema viewer only)
├── data.py                           # Fake data for demo pages (unused by real pages)
└── __init__.py

app.py                                # Streamlit entry point
tests/                                # pytest (no DB): chain math, PO math, tracker helpers, and
                                      # end-to-end flows on an in-memory SQLite stand-in (fake_mysql.py)
scripts/                              # backfill_transfer_pos.py, repair_transfer_data.py (dry-run by default)
```

### Critical Dependencies

- **jute_mr_chain_helpers.py** — pure Python core; imports nothing from pages/DB. No circular imports allowed.
- **transfer.py** — type 1 public API (`save_transfer_step`, `delete_chain_from_step`, `revert_original_mr`; a single hop is only ever removed through `delete_chain_from_step`). All writes inside `DatabaseConnection.get_transaction()`; a save takes its named locks first (`database.named_locks`: `jt_chain_save:<db>` plus the ERP's `jute_po_no:<db>:<branch>` per branch that may receive a PO) and releases them after the commit.
- **warehouse_stock_ops.py** — type 2 public API (`save_marked_batch`, `delete_marked_move`). Keep it independent of chain logic; the `transfer_mode` guard rails must stay.

## Key Implementation Patterns

### 1. The % Rate Increase Widget Bug (SOLVED — twice)

**Root causes (2026-03):** `nonlocal` doesn't cross Streamlit reruns; `value=` param resets widget state every rerun; closures capture stale loop variables.

**Second round (2026-10-03, review P1):** the fix had seeded the box with `value=st.session_state["pct_<root>_<step>"]` — a plain shadow key — and compared the box with that shadow. Streamlit drops a widget's key when the widget is not rendered (another lorry shown), but the shadow key lived on; after a save or delete on another lorry of the month the step dicts were rebuilt (pct 0) while the shadow still said 0.5, so the re-created box showed 0.50 and Save posted 0 % (MR, invoice and Final PO).

**Solution (in `pages/new_transfer_chain.py`, `_render_step_card`):**
```python
# the box is a keyed widget with NO value=, seeded from the step dict only
if pct_input_key not in st.session_state:
    st.session_state[pct_input_key] = dict_pct
new_pct = float(st.number_input("% Rate Increase", key=pct_input_key, ...) or 0)
# the dict follows the box, in the same run, and the chain is recomputed
if abs(new_pct - dict_pct) > 0.0001:
    step["pct_rate_increase"] = new_pct
    _recalculate_chain(all_steps, root_line_items, ...)   # no st.rerun()
```
`_drop_chain_state` (after a save / delete) forgets only the saved lorry's step dicts and every `pct_input_*` key; other lorries' typed steps are kept and rebuilt by `_chain_changed` when the database shows their chain changed. The company box takes `index=` from the kept dict, so a step survives a lorry switch. Reload keeps every widget and re-applies the typed % to the fresh dicts.

**Lessons:** a widget is only ever seeded from, and compared with, the model it edits (the step dict) — never a second copy of its own value; no `st.rerun()` inside a widget handler (it swallowed a Save tapped in the same run); `tests/test_pages.py` holds the headless regression.

### 2. Chain Recalculation

`jute_mr_chain_helpers._recalculate_chain()` is the math engine: takes a step with modified rate/pct, propagates totals forward through subsequent steps (round-then-cascade at kg level), recomputes claim as flat original total per step.

### 3. Session State Management

Use `st.session_state` for widget values, cached data, intermediate workflow state.
Do NOT use: `nonlocal` in callbacks, closure captures of loop variables, module-level globals.

## Testing

```bash
# Import validation
python -c "from src.jutetransfer import jute_mr_chain_helpers, transfer, warehouse_stock_ops; from src.jutetransfer.pages import new_transfer_chain, warehouse_stock, schema_viewer, company_pl_dashboard; print('OK')"

# Unit tests
pytest tests/ -v

# Full app (requires MySQL access + .env)
streamlit run app.py
```

Integration checklist when touching chain logic: rate cascade (10% on step 2 → step 3 updates; −5% propagates), save/reload persistence, edge cases (pending root with no transfers, single-step chain). When touching type 2: a move creates the mode-1 child and its seller invoice and leaves the source line untouched (its view balance drops by the moved kg); move blocked when line is in a live chain; delete removes the invoice and the balance comes back.

The pages have headless tests too (`tests/test_pages.py`, `streamlit.testing.v1.AppTest` on in-memory frames with every write function stubbed): the chain page's % box / Save consistency across lorries, Reload, godown-follows-company, delete confirmation, error paths.

## Development Workflow

### Before Committing

1. No circular imports (chain helpers import only stdlib/third-party).
2. Test the affected feature (cascade / widget state / query shape / marked-move guards).
3. All multi-statement writes go through `get_transaction()` — never partial commits.
4. Remember the scope rule: sls DB only.

### Known housekeeping debt (don't be surprised by these)

- The `[DEBUG]` captions and the `debug_transfer.log` append are gone (2026-10-03); a stale gitignored `src/debug_transfer.log` may still sit on a checkout — it corresponds to no database write and can be deleted. Errors on the pages now go through `logging` (the server log, `.logs/jt.log` on the dev VM), never onto the screen.
- Stray `pages/company_pl_dashboard.py.tmp.*` file.
- `updated_by` is the logged-in VoWERP `user_id` (1 for rows written before 2026-11-17 and under `JT_LEGACY_LOGIN`).
- `docs/invoice_data_flow_step2.md`, `docs/invoice_verification_checklist.md`, `docs/step2_invoice_example.md` and the 2026-03/04 superpowers plans reference the retired `jute_mr.py`/`jute_mr_editor.py` pages — historical only.

## References

- **Process understanding (canonical):** `docs/TRANSFER_PROCESS_UNDERSTANDING.md` — full two-transfer-type explanation, ERP seam, DB evidence, open questions
- **Vertical chain page design:** `docs/NEW_VERTICAL_TRANSFER_CHAIN_PAGE_DESIGN.md`
- **ERP-side context:** `../vowerp3be/CLAUDE.md`, `../vowerp3ui/docs/claude/modules/jute-purchase/`

---

**Last Updated:** 2026-10-23
**Key Constraints:** sls tenant only; `transfer_mode` keeps the two transfer types disjoint; the vertical chain page is the sole chain-editing UI; gate-entry root MRs come from VoWERP, never from this app — lot split/merge edits `jute_mr_li` in place (no new mode-0 MRs), always traceable via `jute_lot_src`
