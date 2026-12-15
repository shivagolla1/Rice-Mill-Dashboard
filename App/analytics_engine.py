"""
Rice Mill Dashboard — Local SQLite Analytics & Zero-Cost Smart Query Engine
===========================================================================
- Indexes per-tenant .mdb files into <tenant_dir>/analytics.db (mtime-tracked).
- Prevents cross-year IO ID collisions by tagging every row with fiscal_year.
- Computes YoY KPIs, variety pricing/volume comparisons, and party/broker rankings.
- Parses plain-English business questions locally with fuzzy party/variety matching.
"""
import os
import re
import json
import sqlite3
import difflib
import threading
from datetime import datetime, date as dobj


_INDEX_LOCKS = {}
_INDEX_LOCKS_GUARD = threading.Lock()


def _get_tenant_lock(tenant_id):
    with _INDEX_LOCKS_GUARD:
        if tenant_id not in _INDEX_LOCKS:
            _INDEX_LOCKS[tenant_id] = threading.Lock()
        return _INDEX_LOCKS[tenant_id]


def _ss(v):
    if v is None:
        return ''
    try:
        return str(v).strip()
    except Exception:
        return ''


def _sf(v):
    try:
        return float(str(v).replace(',', '').strip())
    except Exception:
        return 0.0


def _unscale(v):
    if v is None:
        return 0.0
    tname = type(v).__name__
    if tname == 'int':
        return v / 10000.0
    if tname == 'Decimal':
        return float(v) / 100.0
    return _sf(v)


def _col_i(cols, hints):
    for i, c in enumerate(cols):
        cl = c.lower().strip()
        for h in hints:
            if h.lower() in cl:
                return i
    return None


def _to_date(v):
    if not v:
        return None
    s = _ss(v)
    m = re.match(r'(\d{4})-(\d{2})-(\d{2})', s)
    if m:
        try:
            return dobj(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except Exception:
            pass
    m2 = re.match(r'(\d{2})\.(\d{2})\.(\d{2,4})', s)
    if m2:
        d, mo, y = int(m2.group(1)), int(m2.group(2)), int(m2.group(3))
        if y < 100:
            y += 2000
        try:
            return dobj(y, mo, d)
        except Exception:
            pass
    return None


def _iso_date(v):
    d = _to_date(v)
    return d.strftime('%Y-%m-%d') if d else ''


def _infer_fiscal_year_from_path(mdb_path, fallback_date_str=''):
    base = os.path.basename(mdb_path or '')
    m = re.search(r'(\d{4}-\d{4})', base)
    if m:
        return m.group(1)
    d = _to_date(fallback_date_str)
    if d:
        # Mill fiscal year flips in November (Nov-Oct)
        start_y = d.year if d.month >= 11 else d.year - 1
        return f"{start_y}-{start_y + 1}"
    return 'Current'


def _fiscal_start_date(fiscal_year):
    m = re.match(r'^(\d{4})-(\d{4})$', fiscal_year or '')
    if m:
        return f"{m.group(1)}-11-01"
    return ''


def _extract_mdb_records(mdb_path, tenant_id, read_table_fn):
    """Read and normalize all relevant tables from one .mdb file."""
    io_cols, _, io_rows = read_table_fn('IO', tenant_id=tenant_id, mdb_path=mdb_path)
    det_cols, _, det_rows = read_table_fn('IO Details', tenant_id=tenant_id, mdb_path=mdb_path)
    con_cols, _, con_rows = read_table_fn('Confirmation', tenant_id=tenant_id, mdb_path=mdb_path)
    oth_cols, _, oth_rows = read_table_fn('IO Other Details', tenant_id=tenant_id, mdb_path=mdb_path)
    jnl_cols, _, jnl_rows = read_table_fn('Journal', tenant_id=tenant_id, mdb_path=mdb_path)
    dc_cols, _, dc_rows = read_table_fn('IO DC', tenant_id=tenant_id, mdb_path=mdb_path)

    if not io_cols and not jnl_cols:
        return [], [], [], []

    io_id_i = _col_i(io_cols, ['io id', 'ioid', 'id'])
    bill_no_i = _col_i(io_cols, ['bill no', 'billno'])
    date_i = _col_i(io_cols, ['transaction date', 'date', 'transdate', 'loaded'])
    conf_id_i = _col_i(io_cols, ['confirmation id', 'confirmid', 'confirm id', 'conf'])
    type_i = _col_i(io_cols, ['type'])
    mode_i = _col_i(io_cols, ['mode'])
    io_party_i = _col_i(io_cols, ['party name', 'party', 'partyname'])

    d_ioid_i = _col_i(det_cols, ['io id', 'ioid'])
    variety_i = _col_i(det_cols, ['variety'])
    bags_i = _col_i(det_cols, ['bags'])
    unit_i = _col_i(det_cols, ['unit'])
    qtl_i = _col_i(det_cols, ['quintal', 'qtl', 'qty'])
    rate_i = _col_i(det_cols, ['rate'])
    amount_i = _col_i(det_cols, ['amount'])

    c_id_i = _col_i(con_cols, ['confirmation id', 'conf id', 'id'])
    c_party_i = _col_i(con_cols, ['party name', 'party', 'partyname'])
    c_broker_i = _col_i(con_cols, ['broker name', 'broker'])

    conf_lkp = {}
    for r in con_rows:
        cid = _ss(r[c_id_i]) if c_id_i is not None else ''
        conf_lkp[cid] = {
            'party': _ss(r[c_party_i]) if c_party_i is not None else '',
            'broker': _ss(r[c_broker_i]) if c_broker_i is not None else '',
        }

    det_lkp = {}
    for r in det_rows:
        did = _ss(r[d_ioid_i]) if d_ioid_i is not None else ''
        det_lkp.setdefault(did, []).append(r)

    oth_lkp = {}
    if oth_cols:
        o_ioid_i = _col_i(oth_cols, ['io id', 'ioid'])
        pno_i = _col_i(oth_cols, ['pno'])
        if o_ioid_i is not None and pno_i is not None:
            for r in oth_rows:
                oth_lkp[_ss(r[o_ioid_i])] = _ss(r[pno_i])

    # Journal lookup & full journal rows
    j_id_i = _col_i(jnl_cols, ['journal id'])
    j_ioid_i = _col_i(jnl_cols, ['io id', 'ioid'])
    j_date_i = _col_i(jnl_cols, ['transaction date', 'date', 'paydate'])
    j_dr_i = _col_i(jnl_cols, ['dr account', 'dr', 'debit', 'party'])
    j_cr_i = _col_i(jnl_cols, ['cr account', 'cr', 'credit'])
    j_amt_i = _col_i(jnl_cols, ['amount'])
    j_det_i = _col_i(jnl_cols, ['details'])
    j_type_i = _col_i(jnl_cols, ['type'])

    payments_map = {}
    journal_records = []
    for r in jnl_rows:
        raw_dt = _ss(r[j_date_i]) if j_date_i is not None else ''
        iso_dt = _iso_date(raw_dt)
        amt = _unscale(r[j_amt_i]) if j_amt_i is not None else 0.0
        dr = _ss(r[j_dr_i]) if j_dr_i is not None else ''
        cr = _ss(r[j_cr_i]) if j_cr_i is not None else ''
        ioid = _ss(r[j_ioid_i]) if j_ioid_i is not None else ''
        jid = _ss(r[j_id_i]) if j_id_i is not None else ''
        details = _ss(r[j_det_i]) if j_det_i is not None else ''
        jtype = _ss(r[j_type_i]) if j_type_i is not None else ''
        fy = _infer_fiscal_year_from_path(mdb_path, raw_dt)

        journal_records.append((
            fy, jid, iso_dt, raw_dt, ioid, dr, cr, round(amt, 2), details, jtype
        ))

        if ioid:
            payments_map.setdefault(ioid, {'total': 0.0, 'entries': []})
            payments_map[ioid]['total'] += amt
            payments_map[ioid]['entries'].append({
                'pay_date': iso_dt,
                'pay_raw': raw_dt,
                'dr_account': dr,
                'cr_account': cr,
                'amount': round(amt, 2),
            })

    dc_ioid_i = _col_i(dc_cols, ['io id', 'ioid'])
    dc_cred_i = _col_i(dc_cols, ['credit'])
    dc_deb_i = _col_i(dc_cols, ['debit'])
    dc_map = {}
    if dc_ioid_i is not None and dc_cred_i is not None and dc_deb_i is not None:
        for r in dc_rows:
            ioid = _ss(r[dc_ioid_i])
            if ioid:
                crd = _unscale(r[dc_cred_i])
                deb = _unscale(r[dc_deb_i])
                if crd > 0 or deb > 0:
                    entry = dc_map.setdefault(ioid, {'credit': 0.0, 'debit': 0.0})
                    entry['credit'] += crd
                    entry['debit'] += deb

    orders_records = []
    item_records = []
    payment_records = []
    today = dobj.today()

    for row in io_rows:
        raw_mode = _ss(row[mode_i]) if mode_i is not None else ''
        raw_type = _ss(row[type_i]) if type_i is not None else ''
        mode_val = raw_mode.lower()
        type_val = raw_type.lower()

        if 'sale' in mode_val or 'sale' in type_val:
            mode_norm = 'sales'
        elif 'purchase' in mode_val or 'purchase' in type_val:
            mode_norm = 'purchases'
        else:
            continue

        io_id = _ss(row[io_id_i]) if io_id_i is not None else ''
        bill_no = _ss(row[bill_no_i]) if bill_no_i is not None else ''
        conf_id = _ss(row[conf_id_i]) if conf_id_i is not None else ''
        raw_date = row[date_i] if date_i is not None else ''
        raw_date_str = _ss(raw_date)
        loaded_iso = _iso_date(raw_date)
        loaded_dt = _to_date(raw_date)
        days_since = (today - loaded_dt).days if loaded_dt else None
        fy = _infer_fiscal_year_from_path(mdb_path, raw_date_str)

        conf = conf_lkp.get(conf_id, {'party': '', 'broker': ''})
        io_party = _ss(row[io_party_i]) if io_party_i is not None else ''
        party = conf['party'] or io_party or '—'
        broker = conf['broker'] or '—'

        raw_dets = det_lkp.get(io_id, [])
        total_bags = 0.0
        total_qtl = 0.0
        total_amount = 0.0
        varieties_seen = []

        for dr in raw_dets:
            var = _ss(dr[variety_i]) if variety_i is not None else '—'
            bags = _sf(dr[bags_i]) if bags_i is not None else 0.0
            unit = _ss(dr[unit_i]) if unit_i is not None else ''
            qtl = round(_sf(dr[qtl_i]), 2) if qtl_i is not None else 0.0
            rate = _unscale(dr[rate_i]) if rate_i is not None else 0.0
            amt = round(_unscale(dr[amount_i]), 2) if amount_i is not None else 0.0
            if rate <= 0 and qtl > 0 and amt > 0:
                rate = round(amt / qtl, 2)

            total_bags += bags
            total_qtl += qtl
            total_amount += amt
            if var and var not in varieties_seen:
                varieties_seen.append(var)

            item_records.append((
                fy, io_id, bill_no, mode_norm, loaded_iso, party, broker,
                var or '—', bags, unit, qtl, round(rate, 2), amt
            ))

        total_qtl = round(total_qtl, 2)
        total_amount = round(total_amount, 2)
        pay_info = payments_map.get(io_id, {'total': 0.0, 'entries': []})
        paid_amt = round(pay_info['total'], 2)

        dc = dc_map.get(io_id, {'credit': 0.0, 'debit': 0.0})
        if mode_norm != 'sales':
            balance = round(max(total_amount - dc['credit'] + dc['debit'] - paid_amt, 0.0), 2)
        else:
            balance = round(max(total_amount - paid_amt, 0.0), 2)

        orders_records.append((
            fy, io_id, bill_no, mode_norm, raw_mode, raw_type, loaded_iso, raw_date_str,
            party, broker, ' / '.join(varieties_seen) or '—',
            total_bags, total_qtl, total_amount, paid_amt, balance,
            days_since, oth_lkp.get(io_id, ''),
            dc['credit'], dc['debit']
        ))

        for entry in pay_info['entries']:
            pay_dt = _to_date(entry['pay_raw'])
            dtp = (pay_dt - loaded_dt).days if (loaded_dt and pay_dt) else None
            payment_records.append((
                fy, io_id, bill_no, mode_norm, party, broker, loaded_iso,
                entry['pay_date'], entry['pay_raw'],
                entry['dr_account'], entry['cr_account'],
                entry['amount'], dtp
            ))

    return orders_records, item_records, payment_records, journal_records


def _dedup_analytics_records(per_file_results):
    """Deduplicate carried-forward bills across MDB files using the 7-field signature:
    (mode, bill_no, party, loaded_date, amount, qtl, type) (excludes broker).
    Older file's duplicate is superseded by the newer file's record; any prior partial payments are preserved.
    """
    all_orders = []
    all_items = []
    all_payments = []
    all_journal = []

    seen_cf = {}          # cf_key -> (file_idx, pos_in_all_orders)
    superseded_keys = set()   # (fiscal_year, io_id)
    remap_target = {}         # (old_fy, old_io_id) -> (new_fy, new_io_id)

    for file_idx, (o_list, it_list, pay_list, jnl_list) in enumerate(per_file_results):
        for o in o_list:
            # o indices: 0=fy, 1=io_id, 2=bill_no, 3=mode_norm, 4=raw_mode, 5=raw_type,
            #            6=loaded_iso, 7=loaded_raw, 8=party, 9=broker, 10=variety,
            #            11=bags, 12=qtl, 13=amount, 14=paid, 15=balance, 16=days_since, 17=cd,
            #            18=dc_credit, 19=dc_debit
            bill = (o[2] or '').strip().lower()
            if bill in ('—', '-', 'none', 'null'):
                bill = ''
            cf_key = (
                (o[4] or '').strip().lower(),
                bill,
                (o[8] or '').strip().lower(),
                (o[6] or '').strip(),
                round(float(o[13] or 0), 2),
                round(float(o[12] or 0), 2),
                (o[5] or '').strip().lower(),
            )

            if cf_key is not None and cf_key in seen_cf:
                prev_file_idx, prev_pos = seen_cf[cf_key]
                if file_idx > prev_file_idx:
                    prev_o = all_orders[prev_pos]
                    superseded_keys.add((prev_o[0], prev_o[1]))
                    remap_target[(prev_o[0], prev_o[1])] = (o[0], o[1])
                    all_orders[prev_pos] = list(o)
                    seen_cf[cf_key] = (file_idx, prev_pos)
                    continue

            all_orders.append(list(o))
            if cf_key is not None and cf_key not in seen_cf:
                seen_cf[cf_key] = (file_idx, len(all_orders) - 1)

        all_items.extend(it_list)
        all_payments.extend(pay_list)
        all_journal.extend(jnl_list)

    # Filter out superseded order items
    filtered_items = [it for it in all_items if (it[0], it[1]) not in superseded_keys]

    # Preserve non-duplicate payments if any existed on an older carried-forward record
    order_by_id = {(o[0], o[1]): o for o in all_orders}
    pay_sigs_by_order = {}
    kept_payments = []
    for pay in all_payments:
        oid_key = (pay[0], pay[1])
        if oid_key not in superseded_keys:
            kept_payments.append(pay)
            pay_sigs_by_order.setdefault(oid_key, set()).add(
                (pay[7] or '', round(float(pay[11] or 0), 2), pay[9] or '', pay[10] or '')
            )

    for pay in all_payments:
        oid_key = (pay[0], pay[1])
        if oid_key in superseded_keys:
            target = remap_target.get(oid_key)
            # Follow chain if carried forward across >2 files
            while target in remap_target:
                target = remap_target[target]
            if target and target in order_by_id:
                sig = (pay[7] or '', round(float(pay[11] or 0), 2), pay[9] or '', pay[10] or '')
                sigs = pay_sigs_by_order.setdefault(target, set())
                if sig not in sigs:
                    sigs.add(sig)
                    tgt_o = order_by_id[target]
                    remapped = (
                        target[0], target[1], tgt_o[2], tgt_o[3], tgt_o[8], tgt_o[9],
                        tgt_o[6], pay[7], pay[8], pay[9], pay[10], pay[11], pay[12]
                    )
                    kept_payments.append(remapped)
                    # Update surviving order's paid & balance
                    new_paid = round(float(tgt_o[14] or 0) + float(pay[11] or 0), 2)
                    tgt_o[14] = new_paid
                    if tgt_o[3] == 'sales':
                        tgt_o[15] = round(max(float(tgt_o[13] or 0) - new_paid, 0.0), 2)
                    else:
                        tgt_o[15] = round(max(float(tgt_o[13] or 0) - float(tgt_o[18] or 0) + float(tgt_o[19] or 0) - new_paid, 0.0), 2)

    # Strip internal dc_credit/dc_debit helper fields (indices 18, 19) before SQLite insert
    final_orders = [tuple(o[:18]) for o in all_orders]
    return final_orders, filtered_items, kept_payments, all_journal


def ensure_analytics_index(tenant_id, tenant_dir, mdb_paths, read_table_fn):
    """Build or reuse <tenant_dir>/analytics.db when .mdb mtimes match."""
    db_path = os.path.join(tenant_dir, 'analytics.db')
    state = []
    for p in sorted(mdb_paths):
        try:
            state.append([p, os.path.getmtime(p)])
        except Exception:
            pass
    state_json = json.dumps({'schema': 3, 'files': state})

    lock = _get_tenant_lock(tenant_id)
    with lock:
        if os.path.exists(db_path):
            try:
                conn = sqlite3.connect(db_path)
                cur = conn.cursor()
                cur.execute("SELECT val FROM meta WHERE key='mdb_state'")
                row = cur.fetchone()
                conn.close()
                if row and row[0] == state_json:
                    return db_path
            except Exception:
                pass

        per_file = []
        for p in sorted(mdb_paths):
            per_file.append(_extract_mdb_records(p, tenant_id, read_table_fn))

        all_orders, all_items, all_payments, all_journal = _dedup_analytics_records(per_file)

        tmp_db = db_path + '.tmp'
        if os.path.exists(tmp_db):
            try:
                os.remove(tmp_db)
            except Exception:
                pass

        conn = sqlite3.connect(tmp_db)
        try:
            cur = conn.cursor()
            cur.executescript("""
                CREATE TABLE meta (key TEXT PRIMARY KEY, val TEXT);
                CREATE TABLE orders (
                    fiscal_year TEXT, io_id TEXT, bill_no TEXT, mode TEXT,
                    raw_mode TEXT, order_type TEXT,
                    loaded_date TEXT, loaded_raw TEXT, party TEXT, broker TEXT,
                    variety TEXT, bags REAL, qtl REAL, amount REAL,
                    paid REAL, balance REAL, days_since_load INTEGER, cd TEXT
                );
                CREATE TABLE order_items (
                    fiscal_year TEXT, io_id TEXT, bill_no TEXT, mode TEXT,
                    loaded_date TEXT, party TEXT, broker TEXT, variety TEXT,
                    bags REAL, unit TEXT, qtl REAL, rate REAL, amount REAL
                );
                CREATE TABLE payments (
                    fiscal_year TEXT, io_id TEXT, bill_no TEXT, mode TEXT,
                    party TEXT, broker TEXT, loaded_date TEXT, pay_date TEXT, pay_raw TEXT,
                    dr_account TEXT, cr_account TEXT, amount REAL, days_to_pay INTEGER
                );
                CREATE TABLE journal (
                    fiscal_year TEXT, journal_id TEXT, tx_date TEXT, raw_date TEXT,
                    io_id TEXT, dr_account TEXT, cr_account TEXT, amount REAL,
                    details TEXT, type TEXT
                );
            """)
            cur.executemany(
                "INSERT INTO orders VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                all_orders
            )
            cur.executemany(
                "INSERT INTO order_items VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                all_items
            )
            cur.executemany(
                "INSERT INTO payments VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                all_payments
            )
            cur.executemany(
                "INSERT INTO journal VALUES (?,?,?,?,?,?,?,?,?,?)",
                all_journal
            )
            cur.executescript("""
                CREATE INDEX idx_orders_fy_mode ON orders(fiscal_year, mode, loaded_date);
                CREATE INDEX idx_orders_party ON orders(party);
                CREATE INDEX idx_items_fy_mode_var ON order_items(fiscal_year, mode, variety);
                CREATE INDEX idx_pay_party ON payments(party, pay_date);
                CREATE INDEX idx_jnl_fy_date ON journal(fiscal_year, tx_date);
            """)
            cur.execute("INSERT INTO meta VALUES ('mdb_state', ?)", (state_json,))
            conn.commit()
        finally:
            conn.close()

        os.replace(tmp_db, db_path)
        return db_path


def _pct_change(old_val, new_val):
    if old_val and abs(old_val) > 1e-9:
        return round(((new_val - old_val) / old_val) * 100.0, 2)
    if new_val and abs(new_val) > 1e-9:
        return None
    return 0.0


def _shift_year(date_str, delta_years):
    if not date_str:
        return ''
    try:
        d = datetime.strptime(date_str, '%Y-%m-%d').date()
        try:
            return d.replace(year=d.year + delta_years).strftime('%Y-%m-%d')
        except ValueError:
            # Feb 29 -> Feb 28
            return d.replace(year=d.year + delta_years, day=28).strftime('%Y-%m-%d')
    except Exception:
        return ''


def _year_start_int(fy):
    m = re.match(r'^(\d{4})-(\d{4})$', fy or '')
    return int(m.group(1)) if m else 0


def get_analytics_overview(db_path, date_from=None, date_to=None, preset='season'):
    """Compute current-period KPIs, paddy avg rates, variety breakdown, and top parties/brokers
    across all uploaded .mdb files combined (handles seasons spanning multiple .mdb files)."""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        cur = conn.cursor()
        cur.execute("SELECT DISTINCT fiscal_year FROM orders WHERE fiscal_year != '' ORDER BY fiscal_year ASC")
        years = [r[0] for r in cur.fetchall()]
        cur.execute("SELECT MIN(loaded_date), MAX(loaded_date) FROM orders WHERE loaded_date != ''")
        row_bounds = cur.fetchone()
        min_dt_str = (row_bounds[0] or '') if row_bounds else ''
        max_dt_str = (row_bounds[1] or '') if row_bounds else ''

        if not years and not max_dt_str:
            return {'years': [], 'empty': True}

        latest_dt = _to_date(max_dt_str) or dobj.today()
        season_start_yr = latest_dt.year if latest_dt.month >= 10 else latest_dt.year - 1

        if preset == 'all':
            eff_from = ''
            eff_to = ''
            period_label = f"All Data ({min_dt_str or 'Start'} to {max_dt_str or 'Latest'})"
        elif preset == 'prev_season':
            eff_from = f"{season_start_yr - 1}-10-01"
            eff_to = f"{season_start_yr}-09-30"
            period_label = f"Prior Season ({eff_from} to {eff_to})"
        elif preset == 'custom' or date_from or date_to:
            eff_from = (date_from or '').strip()
            eff_to = (date_to or '').strip()
            preset = 'custom'
            period_label = f"{eff_from or min_dt_str or 'Start'} to {eff_to or max_dt_str or 'Latest'}"
        else:
            preset = 'season'
            eff_from = f"{season_start_yr}-10-01"
            eff_to = max_dt_str or latest_dt.strftime('%Y-%m-%d')
            period_label = f"Current Season ({eff_from} to {eff_to})"

        clauses = []
        params = []
        if eff_from:
            clauses.append("loaded_date >= ?")
            params.append(eff_from)
        if eff_to:
            clauses.append("loaded_date <= ?")
            params.append(eff_to)
        where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        and_sql = ("AND " + " AND ".join(clauses)) if clauses else ""

        # Section 1: Headline KPIs
        cur.execute(f"""
            SELECT mode,
                   COUNT(*) as cnt,
                   COALESCE(SUM(bags), 0) as bags,
                   COALESCE(SUM(qtl), 0) as qtl,
                   COALESCE(SUM(amount), 0) as amt,
                   COALESCE(SUM(balance), 0) as bal
            FROM orders
            {where_sql}
            GROUP BY mode
        """, params)

        kpis = {
            'sales_amount': 0.0, 'sales_qtl': 0.0, 'sales_bags': 0.0, 'sales_count': 0,
            'sales_outstanding': 0.0,
            'purchases_amount': 0.0, 'purchases_qtl': 0.0, 'purchases_bags': 0.0, 'purchases_count': 0,
            'purchases_outstanding': 0.0,
        }
        for r in cur.fetchall():
            m = r['mode']
            if m == 'sales':
                kpis['sales_amount'] = round(r['amt'], 2)
                kpis['sales_qtl'] = round(r['qtl'], 2)
                kpis['sales_bags'] = round(r['bags'], 2)
                kpis['sales_count'] = int(r['cnt'])
                kpis['sales_outstanding'] = round(r['bal'], 2)
            elif m == 'purchases':
                kpis['purchases_amount'] = round(r['amt'], 2)
                kpis['purchases_qtl'] = round(r['qtl'], 2)
                kpis['purchases_bags'] = round(r['bags'], 2)
                kpis['purchases_count'] = int(r['cnt'])
                kpis['purchases_outstanding'] = round(r['bal'], 2)

        # Section 2: Variety-Wise Breakdown
        def _fetch_varieties(mode):
            cur.execute(f"""
                SELECT variety,
                       COUNT(DISTINCT fiscal_year || ':' || io_id) as orders_cnt,
                       COALESCE(SUM(bags), 0) as bags,
                       COALESCE(SUM(qtl), 0) as qtl,
                       COALESCE(SUM(amount), 0) as amt,
                       MIN(CASE WHEN rate > 0 THEN rate ELSE NULL END) as min_rate,
                       MAX(CASE WHEN rate > 0 THEN rate ELSE NULL END) as max_rate
                FROM order_items
                WHERE mode = ? {and_sql}
                GROUP BY variety
                ORDER BY amt DESC
            """, (mode, *params))
            rows = []
            for r in cur.fetchall():
                q = round(r['qtl'], 2)
                a = round(r['amt'], 2)
                rows.append({
                    'variety': r['variety'],
                    'orders': int(r['orders_cnt']),
                    'bags': round(r['bags'], 2),
                    'qtl': q,
                    'amount': a,
                    'avg_rate': round(a / q, 2) if q > 0 else 0.0,
                    'min_rate': round(r['min_rate'], 2) if r['min_rate'] is not None else 0.0,
                    'max_rate': round(r['max_rate'], 2) if r['max_rate'] is not None else 0.0,
                })
            return rows

        pur_vars = _fetch_varieties('purchases')
        sales_vars = _fetch_varieties('sales')

        def _extract_paddy_rice_key(name):
            s = re.sub(r'[()\[\]\-_.,/]+', ' ', (name or '').lower())
            tokens = [t for t in s.split() if t not in ('paddy', 'raw', 'rice')]
            return ' '.join(tokens).strip()

        raw_rice_sold_by_key = {}
        for r in sales_vars:
            vl = r['variety'].lower()
            if 'raw' in vl and 'rice' in vl and not any(x in vl for x in ('broken', 'bran', 'husk', 'paddy')):
                k = _extract_paddy_rice_key(r['variety'])
                if k:
                    raw_rice_sold_by_key[k] = raw_rice_sold_by_key.get(k, 0.0) + float(r['qtl'] or 0.0)

        paddy_rates = []
        for r in pur_vars:
            if 'paddy' not in r['variety'].lower():
                continue
            q = float(r['qtl'] or 0.0)
            gross_rice = round(q * 0.60, 2)
            gross_veh = round(gross_rice / 300.0, 2)
            key = _extract_paddy_rice_key(r['variety'])
            sold_rice = round(raw_rice_sold_by_key.get(key, 0.0), 2) if key else 0.0
            bal_rice = round(max(gross_rice - sold_rice, 0.0), 2)
            bal_veh = round(bal_rice / 300.0, 2)
            paddy_rates.append({
                'variety': r['variety'],
                'orders': r['orders'],
                'bags': r['bags'],
                'qtl': r['qtl'],
                'avg_rate': r['avg_rate'],
                'min_rate': r['min_rate'],
                'max_rate': r['max_rate'],
                'amount': r['amount'],
                'rice_qtl': bal_rice,
                'vehicles': bal_veh,
                'gross_rice_qtl': gross_rice,
                'gross_vehicles': gross_veh,
                'sold_rice_qtl': sold_rice,
                'balance_rice_qtl': bal_rice,
                'balance_vehicles': bal_veh,
            })

        kpis['paddy_rates'] = paddy_rates
        kpis['paddy_total_gross_vehicles'] = round(sum(p['gross_vehicles'] for p in paddy_rates), 2)
        kpis['paddy_total_vehicles'] = round(sum(p['balance_vehicles'] for p in paddy_rates), 2)

        # Section 3: Top Parties & Brokers
        def _fetch_rankings(group_col, mode_filter=None):
            mode_sql = " AND mode = ?" if mode_filter else ""
            q_params = (*params, mode_filter) if mode_filter else params
            cur.execute(f"""
                SELECT {group_col} as name,
                       COUNT(*) as orders,
                       COALESCE(SUM(qtl), 0) as qtl,
                       COALESCE(SUM(amount), 0) as amount,
                       COALESCE(SUM(paid), 0) as paid,
                       COALESCE(SUM(balance), 0) as balance
                FROM orders
                WHERE {group_col} != '—' AND {group_col} != '' {and_sql}{mode_sql}
                GROUP BY {group_col}
                ORDER BY amount DESC
            """, q_params)
            return [
                {
                    'name': r['name'],
                    'orders': int(r['orders']),
                    'qtl': round(r['qtl'], 2),
                    'amount': round(r['amount'], 2),
                    'paid': round(r['paid'], 2),
                    'balance': round(r['balance'], 2),
                    'avg_rate': round(r['amount'] / r['qtl'], 2) if r['qtl'] > 0 else 0.0,
                }
                for r in cur.fetchall()
            ]

        return {
            'empty': False,
            'years': years,
            'preset': preset,
            'date_from': eff_from,
            'date_to': eff_to,
            'min_date': min_dt_str,
            'max_date': max_dt_str,
            'period_label': period_label,
            'kpis': kpis,
            'varieties': {
                'purchases': pur_vars,
                'sales': sales_vars,
            },
            'rankings': {
                'vendors': _fetch_rankings('party', 'purchases'),
                'buyers': _fetch_rankings('party', 'sales'),
                'brokers': _fetch_rankings('broker', None),
            }
        }
    finally:
        conn.close()


# ── ZERO-COST SMART LOCAL QUERY AGENT ─────────────────────────────────────────

_MONTH_MAP = {
    'jan': 1, 'january': 1, 'feb': 2, 'february': 2, 'mar': 3, 'march': 3,
    'apr': 4, 'april': 4, 'may': 5, 'jun': 6, 'june': 6, 'jul': 7, 'july': 7,
    'aug': 8, 'august': 8, 'sep': 9, 'sept': 9, 'september': 9,
    'oct': 10, 'october': 10, 'nov': 11, 'november': 11, 'dec': 12, 'december': 12,
}

_STOP_WORDS = {
    'what', 'have', 'has', 'had', 'we', 'our', 'the', 'a', 'an', 'to', 'for', 'from',
    'in', 'on', 'of', 'by', 'at', 'is', 'was', 'were', 'are', 'how', 'much', 'many',
    'all', 'total', 'avg', 'average', 'rate', 'price', 'pricing', 'paid', 'pay',
    'payment', 'payments', 'prior', 'before', 'last', 'this', 'current', 'year',
    'years', 'season', 'seasons', 'month', 'months', 'compare', 'vs', 'versus', 'with', 'and', 'or',
    'between', 'pending', 'balance', 'due', 'dues', 'unpaid', 'owe', 'owes',
    'outstanding', 'top', 'highest', 'lowest', 'min', 'max', 'purchased', 'purchase',
    'purchases', 'bought', 'buy', 'sold', 'sale', 'sales', 'sell', 'vendor',
    'vendors', 'supplier', 'suppliers', 'party', 'parties', 'buyer', 'buyers',
    'customer', 'customers', 'broker', 'brokers', 'bags', 'qtl', 'quintal',
    'quintals', 'volume', 'amount', 'spend', 'spent', 'revenue', 'give', 'me',
    'show', 'list', 'find', 'check', 'get', 'about', 'regarding', 'did', 'do',
    'does', 'data', 'orders', 'bills', 'bill', 'freight', 'labour', 'labor',
    'hamali', 'expense', 'expenses', 'history', 'till', 'now', 'today',
    'monthly', 'month', 'months', 'wise', 'per', 'karchu', 'kharchu',
    'debit', 'jama', 'credit', 'account', 'accounts',
}


def _clean_tokens(text):
    return [t for t in re.findall(r'[a-z0-9]+', (text or '').lower()) if t not in _STOP_WORDS]


def _match_entities(question, candidates, min_score=0.72):
    """Find best matching database party/broker/variety names inside question."""
    q_lower = (question or '').lower()
    q_norm = ' '.join(re.findall(r'[a-z0-9]+', q_lower))
    q_tokens = _clean_tokens(question)

    exact_hits = []
    fuzzy_hits = []

    for c in candidates:
        if not c or c == '—':
            continue
        c_norm = ' '.join(re.findall(r'[a-z0-9]+', c.lower()))
        if not c_norm:
            continue

        # Direct phrase hit inside question
        if len(c_norm) >= 3 and re.search(r'(?:^|\b)' + re.escape(c_norm) + r'(?:\b|$)', q_norm):
            exact_hits.append((1.0, c))
            continue

        c_tokens = [t for t in c_norm.split() if len(t) >= 2 and t not in _STOP_WORDS]
        if not c_tokens or not q_tokens:
            continue

        # Token overlap + fuzzy token check
        matched_t = 0
        for ct in c_tokens:
            if ct in q_tokens:
                matched_t += 1
            elif any(difflib.SequenceMatcher(None, ct, qt).ratio() >= 0.84 for qt in q_tokens if len(qt) >= 3):
                matched_t += 0.85

        token_coverage = matched_t / len(c_tokens)
        # Also test contiguous n-gram similarity against candidate name
        n_len = len(c_tokens)
        best_seq = 0.0
        for i in range(max(1, len(q_tokens) - n_len + 1)):
            seg = ' '.join(q_tokens[i:i + n_len])
            ratio = difflib.SequenceMatcher(None, seg, ' '.join(c_tokens)).ratio()
            if ratio > best_seq:
                best_seq = ratio

        score = max(token_coverage, best_seq)
        if score >= min_score and matched_t >= 1:
            fuzzy_hits.append((score, c))

    if exact_hits:
        exact_hits.sort(key=lambda x: (-x[0], -len(x[1])))
        # Keep longest / non-overlapping exact matches
        best_len = len(exact_hits[0][1])
        return [name for _, name in exact_hits if len(name) >= best_len - 4 or best_len <= 5]

    if fuzzy_hits:
        fuzzy_hits.sort(key=lambda x: (-x[0], -len(x[1])))
        top_score = fuzzy_hits[0][0]
        return [name for sc, name in fuzzy_hits if sc >= max(min_score, top_score - 0.08)][:5]

    return []


def _parse_single_date(text_part, default_year=None):
    t = re.sub(r'[?!.,]+$', '', text_part.strip().lower()).strip()
    # YYYY-MM-DD
    m = re.match(r'^(\d{4})-(\d{1,2})-(\d{1,2})$', t)
    if m:
        return dobj(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    # DD/MM/YYYY or DD.MM.YYYY or DD-MM-YYYY
    m = re.match(r'^(\d{1,2})[./-](\d{1,2})[./-](\d{2,4})$', t)
    if m:
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if y < 100:
            y += 2000
        return dobj(y, mo, d)
    # "sept 1 2026" or "1 sept 2026" or "nov 3rd"
    m = re.match(r'^([a-z]+)\s+(\d{1,2})(?:st|nd|rd|th)?(?:\s*,?\s*(\d{4}))?$', t)
    if m and m.group(1) in _MONTH_MAP:
        mo = _MONTH_MAP[m.group(1)]
        day = int(m.group(2))
        yr = int(m.group(3)) if m.group(3) else (default_year or dobj.today().year)
        return dobj(yr, mo, day)
    m = re.match(r'^(\d{1,2})(?:st|nd|rd|th)?\s+([a-z]+)(?:\s*,?\s*(\d{4}))?$', t)
    if m and m.group(2) in _MONTH_MAP:
        day = int(m.group(1))
        mo = _MONTH_MAP[m.group(2)]
        yr = int(m.group(3)) if m.group(3) else (default_year or dobj.today().year)
        return dobj(yr, mo, day)
    return None


def _extract_time_filter(question, available_years):
    """Extract fiscal year or date_from/date_to from natural language."""
    q = (question or '').lower()
    today = dobj.today()
    years_sorted = sorted(available_years)
    latest_fy = years_sorted[-1] if years_sorted else ''
    prev_fy = years_sorted[-2] if len(years_sorted) >= 2 else ''

    # 1. Explicit fiscal year like 2025-2026 or 2025-26
    fy_matches = re.findall(r'\b(20\d{2})\s*[-/]\s*(20\d{2}|\d{2})\b', q)
    matched_fys = []
    for y1, y2_raw in fy_matches:
        y2 = y2_raw if len(y2_raw) == 4 else f"20{y2_raw}"
        fy = f"{y1}-{y2}"
        if fy in years_sorted and fy not in matched_fys:
            matched_fys.append(fy)
    if len(matched_fys) == 1:
        return {'fiscal_year': matched_fys[0], 'date_from': None, 'date_to': None, 'label': f"FY {matched_fys[0]}"}
    if len(matched_fys) >= 2:
        return {'fiscal_year': None, 'date_from': None, 'date_to': None, 'label': " vs ".join(f"FY {f}" for f in matched_fys)}

    # 2. Explicit "from X to Y" or "between X and Y"
    m_rng = re.search(
        r'(?:from|between)\s+([a-z0-9./,\s-]+?)\s+(?:to|and|-)\s+([a-z0-9./,\s-]+?)(?:\s+(?:for|in|by|of|with|who|what)|[?!.,]*$)',
        q
    )
    if m_rng:
        try:
            d1 = _parse_single_date(m_rng.group(1), default_year=today.year)
            d2 = _parse_single_date(m_rng.group(2), default_year=d1.year if d1 else today.year)
            if d1 and d2:
                if d1 > d2:
                    d1, d2 = d2, d1
                return {
                    'fiscal_year': None,
                    'date_from': d1.strftime('%Y-%m-%d'),
                    'date_to': d2.strftime('%Y-%m-%d'),
                    'label': f"{d1.strftime('%d %b %Y')} to {d2.strftime('%d %b %Y')}"
                }
        except Exception:
            pass

    # 3. Specific month (+ optional year), e.g. "oct 2026" or "in november"
    month_pat = r'\b(' + '|'.join(_MONTH_MAP.keys()) + r')(?:\s+(\d{4}))?\b'
    m_mo = re.search(month_pat, q)
    if m_mo:
        mo = _MONTH_MAP[m_mo.group(1)]
        yr = int(m_mo.group(2)) if m_mo.group(2) else (today.year if mo <= today.month else today.year - 1)
        import calendar
        last_day = calendar.monthrange(yr, mo)[1]
        d1 = dobj(yr, mo, 1)
        d2 = dobj(yr, mo, last_day)
        return {
            'fiscal_year': None,
            'date_from': d1.strftime('%Y-%m-%d'),
            'date_to': d2.strftime('%Y-%m-%d'),
            'label': d1.strftime('%b %Y')
        }

    # 4. Relative words (current season starts Oct 1 across all uploaded files)
    has_last_yr = bool(re.search(r'\b(last\s+year|prior\s+year|previous\s+year|last\s+season|prior\s+season)\b', q))
    has_this_yr = bool(re.search(r'\b(this\s+year|current\s+year|this\s+season|current\s+season)\b', q))
    if has_last_yr and has_this_yr:
        return {'fiscal_year': None, 'date_from': None, 'date_to': None, 'label': f"FY {prev_fy} vs FY {latest_fy}" if prev_fy and latest_fy else 'All Years'}
    if has_last_yr and prev_fy:
        return {'fiscal_year': prev_fy, 'date_from': None, 'date_to': None, 'label': f"FY {prev_fy}"}
    if has_this_yr:
        season_start_yr = today.year if today.month >= 10 else today.year - 1
        d1_str = f"{season_start_yr}-10-01"
        return {'fiscal_year': None, 'date_from': d1_str, 'date_to': None, 'label': f"Current Season ({d1_str} onwards)"}
    if re.search(r'\bthis\s+month\b', q):
        d1 = dobj(today.year, today.month, 1)
        return {'fiscal_year': None, 'date_from': d1.strftime('%Y-%m-%d'), 'date_to': today.strftime('%Y-%m-%d'), 'label': d1.strftime('%b %Y')}
    if re.search(r'\blast\s+month\b', q):
        import calendar
        mo = today.month - 1 or 12
        yr = today.year if today.month > 1 else today.year - 1
        d1 = dobj(yr, mo, 1)
        d2 = dobj(yr, mo, calendar.monthrange(yr, mo)[1])
        return {'fiscal_year': None, 'date_from': d1.strftime('%Y-%m-%d'), 'date_to': d2.strftime('%Y-%m-%d'), 'label': d1.strftime('%b %Y')}

    return {'fiscal_year': None, 'date_from': None, 'date_to': None, 'label': 'All Years'}


def _fmt_rs(val):
    return f"Rs. {val:,.0f}"


def _fmt_qtl(val):
    return f"{val:,.2f} Qtl"


def ask_analytics(db_path, question):
    """Answer natural-language questions against the tenant's SQLite index at zero cost."""
    q = (question or '').strip()
    if not q:
        return {'status': 'error', 'message': 'Please enter a question.'}

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        cur = conn.cursor()
        cur.execute("SELECT DISTINCT fiscal_year FROM orders WHERE fiscal_year != '' ORDER BY fiscal_year ASC")
        years = [r[0] for r in cur.fetchall()]
        cur.execute("SELECT DISTINCT party FROM orders WHERE party != '' AND party != '—'")
        all_parties = [r[0] for r in cur.fetchall()]
        cur.execute("SELECT DISTINCT broker FROM orders WHERE broker != '' AND broker != '—'")
        all_brokers = [r[0] for r in cur.fetchall()]
        cur.execute("SELECT DISTINCT variety FROM order_items WHERE variety != '' AND variety != '—'")
        all_varieties = [r[0] for r in cur.fetchall()]
        cur.execute("SELECT DISTINCT cr_account FROM journal WHERE cr_account != '' AND cr_account != '—'")
        all_cr_accounts = [r[0] for r in cur.fetchall()]

        q_lower = q.lower()
        matched_varieties = _match_entities(q, all_varieties, min_score=0.72)
        matched_parties = _match_entities(q, all_parties, min_score=0.72)
        matched_brokers = _match_entities(q, all_brokers, min_score=0.75) if not matched_parties else []
        matched_cr = _match_entities(q, all_cr_accounts, min_score=0.72)
        is_monthly = bool(re.search(r'\b(monthly|month[\s-]+wise|per\s+month|by\s+month)\b', q_lower))
        tf = _extract_time_filter(q, years)

        # Detect mode
        mode = None
        if re.search(r'\b(sold|sale|sales|sell|buyer|buyers|customer|customers|receivable|receivables|owes?\s+us)\b', q_lower):
            mode = 'sales'
        elif re.search(r'\b(purchased|purchase|purchases|bought|buy|vendor|vendors|supplier|suppliers|payable|payables|paid\s+to|we\s+paid)\b', q_lower):
            mode = 'purchases'

        # Detect limit
        m_lim = re.search(r'\btop\s+(\d+)\b', q_lower)
        limit_n = min(int(m_lim.group(1)), 50) if m_lim else 10

        # Detect intent
        if re.search(r'\b(compare|vs|versus|difference|yoy|year\s+over\s+year)\b', q_lower):
            intent = 'compare'
        elif re.search(r'\b(freight|frieght|labour|labor|hamali|construction|godown|expense|expenses)\b', q_lower):
            intent = 'expenses'
        elif re.search(r'\b(paid|pay|payment|payments|settled|given)\b', q_lower) and not re.search(r'\b(pending|unpaid|due|dues|balance|owe)\b', q_lower):
            intent = 'payments'
        elif re.search(r'\b(pending|balance|due|dues|unpaid|owe|owes|outstanding)\b', q_lower):
            intent = 'pending'
        elif re.search(r'\b(avg|average|price|pricing|rate|rates|highest\s+rate|lowest\s+rate|min\s+rate|max\s+rate)\b', q_lower):
            intent = 'pricing'
        elif re.search(r'\b(top|biggest|largest|most|ranking|rankings)\b', q_lower):
            intent = 'top'
        else:
            intent = 'totals'

        def _where_clauses(alias=''):
            p = f"{alias}." if alias else ""
            clauses, params = [], []
            if tf['fiscal_year']:
                clauses.append(f"{p}fiscal_year = ?")
                params.append(tf['fiscal_year'])
            if tf['date_from']:
                clauses.append(f"{p}loaded_date >= ?")
                params.append(tf['date_from'])
            if tf['date_to']:
                clauses.append(f"{p}loaded_date <= ?")
                params.append(tf['date_to'])
            if mode:
                clauses.append(f"{p}mode = ?")
                params.append(mode)
            if matched_parties:
                ph = ','.join(['?'] * len(matched_parties))
                clauses.append(f"{p}party IN ({ph})")
                params.extend(matched_parties)
            elif matched_brokers:
                ph = ','.join(['?'] * len(matched_brokers))
                clauses.append(f"{p}broker IN ({ph})")
                params.extend(matched_brokers)
            return clauses, params

        if intent == 'payments' and not matched_parties and not matched_brokers:
            rem = _clean_tokens(q)
            if rem:
                like_hits = [p for p in all_parties if all(tok in p.lower() for tok in rem[:2])]
                if like_hits:
                    matched_parties = like_hits[:5]

        interp_parts = [f"Intent: {intent.title()}"]
        if mode:
            interp_parts.append(f"Mode: {mode.title()}")
        if matched_parties:
            interp_parts.append(f"Party: {', '.join(matched_parties[:3])}")
        if matched_brokers:
            interp_parts.append(f"Broker: {', '.join(matched_brokers[:3])}")
        if matched_varieties:
            interp_parts.append(f"Variety: {', '.join(matched_varieties[:3])}")
        if intent == 'expenses' and matched_cr:
            interp_parts.append(f"Debit/Karchu: {', '.join(matched_cr[:3])}")
        interp_parts.append(f"Period: {tf['label']}")
        interpreted_as = "  •  ".join(interp_parts)

        # ── 1. PAYMENTS HISTORY ───────────────────────────────────────
        if intent == 'payments':

            clauses, params = _where_clauses()
            where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""

            cur.execute(f"""
                SELECT COUNT(*) as cnt, COALESCE(SUM(amount),0) as billed,
                       COALESCE(SUM(paid),0) as paid, COALESCE(SUM(balance),0) as balance
                FROM orders {where_sql}
            """, params)
            agg = cur.fetchone()

            cur.execute(f"""
                SELECT fiscal_year, bill_no, io_id, mode, party, loaded_date, pay_date,
                       dr_account, cr_account, amount, days_to_pay
                FROM payments
                {where_sql}
                ORDER BY pay_date DESC, loaded_date DESC
                LIMIT 100
            """, params)
            pay_rows = [dict(r) for r in cur.fetchall()]

            target_lbl = ', '.join(matched_parties) if matched_parties else ('All Parties')
            answer = (
                f"Found {int(agg['cnt'])} bills and {len(pay_rows)} payment entries for {target_lbl} ({tf['label']}). "
                f"Total Paid: {_fmt_rs(agg['paid'])} out of {_fmt_rs(agg['billed'])} billed "
                f"(Pending Balance: {_fmt_rs(agg['balance'])})."
            )
            return {
                'status': 'ok',
                'interpreted_as': interpreted_as,
                'matched_entities': matched_parties or matched_brokers,
                'answer': answer,
                'cards': [
                    {'label': 'Total Paid', 'value': _fmt_rs(agg['paid']), 'sub': f"{len(pay_rows)} payment entries"},
                    {'label': 'Total Billed', 'value': _fmt_rs(agg['billed']), 'sub': f"{int(agg['cnt'])} bills"},
                    {'label': 'Pending Balance', 'value': _fmt_rs(agg['balance']), 'sub': tf['label']},
                ],
                'columns': ['FY', 'Bill #', 'Party', 'Bill Date', 'Pay Date', 'Amount (Rs.)', 'Days to Pay', 'Account'],
                'rows': [
                    [
                        r['fiscal_year'], r['bill_no'] or r['io_id'], r['party'],
                        r['loaded_date'], r['pay_date'] or r['pay_raw'],
                        round(r['amount'], 2), r['days_to_pay'] if r['days_to_pay'] is not None else '—',
                        r['cr_account'] or r['dr_account'] or '—'
                    ]
                    for r in pay_rows
                ],
            }

        # ── 2. PENDING / BALANCE DUES ─────────────────────────────────
        if intent == 'pending':
            clauses, params = _where_clauses()
            clauses.append("balance > 0")
            where_sql = "WHERE " + " AND ".join(clauses)

            cur.execute(f"""
                SELECT COUNT(*) as cnt, COALESCE(SUM(amount),0) as billed,
                       COALESCE(SUM(paid),0) as paid, COALESCE(SUM(balance),0) as balance
                FROM orders {where_sql}
            """, params)
            agg = cur.fetchone()

            cur.execute(f"""
                SELECT fiscal_year, bill_no, io_id, mode, party, loaded_date, variety, amount, paid, balance, days_since_load
                FROM orders {where_sql}
                ORDER BY balance DESC
                LIMIT 100
            """, params)
            bill_rows = [dict(r) for r in cur.fetchall()]
            return {
                'status': 'ok',
                'interpreted_as': interpreted_as,
                'matched_entities': matched_parties or matched_varieties,
                'answer': f"{int(agg['cnt'])} pending bills totaling {_fmt_rs(agg['balance'])} due ({tf['label']}).",
                'cards': [
                    {'label': 'Total Pending', 'value': _fmt_rs(agg['balance']), 'sub': f"{int(agg['cnt'])} open bills"},
                    {'label': 'Total Billed', 'value': _fmt_rs(agg['billed']), 'sub': f"Paid: {_fmt_rs(agg['paid'])}"},
                ],
                'columns': ['FY', 'Type', 'Bill #', 'Date', 'Party', 'Variety', 'Amount', 'Paid', 'Balance'],
                'rows': [
                    [r['fiscal_year'], r['mode'].title(), r['bill_no'] or r['io_id'], r['loaded_date'], r['party'], r['variety'], round(r['amount'], 2), round(r['paid'], 2), round(r['balance'], 2)]
                    for r in bill_rows
                ],
            }

        # ── 3. COMPARE YEARS (YoY) ────────────────────────────────────
        if intent == 'compare':
            if len(years) < 2:
                return {
                    'status': 'ok',
                    'interpreted_as': interpreted_as,
                    'matched_entities': matched_varieties or matched_parties,
                    'answer': f"Only 1 fiscal year ({years[0] if years else 'none'}) is currently uploaded. Upload a second year file to compare.",
                    'cards': [], 'columns': [], 'rows': []
                }
            clauses, params = _where_clauses()
            if matched_varieties:
                ph = ','.join(['?'] * len(matched_varieties))
                clauses.append(f"variety IN ({ph})")
                params.extend(matched_varieties)
            where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
            cur.execute(f"""
                SELECT fiscal_year, mode,
                       COUNT(DISTINCT fiscal_year || ':' || io_id) as orders,
                       COALESCE(SUM(bags),0) as bags,
                       COALESCE(SUM(qtl),0) as qtl,
                       COALESCE(SUM(amount),0) as amount,
                       MIN(CASE WHEN rate > 0 THEN rate ELSE NULL END) as min_rate,
                       MAX(CASE WHEN rate > 0 THEN rate ELSE NULL END) as max_rate
                FROM order_items
                {where_sql}
                GROUP BY fiscal_year, mode
                ORDER BY fiscal_year ASC, mode ASC
            """, params)
            cmp_rows = [dict(r) for r in cur.fetchall()]
            cards = []
            for r in cmp_rows:
                avg_r = round(r['amount'] / r['qtl'], 2) if r['qtl'] > 0 else 0.0
                cards.append({
                    'label': f"{r['fiscal_year']} ({r['mode'].title()})",
                    'value': _fmt_rs(r['amount']),
                    'sub': f"{_fmt_qtl(r['qtl'])}  •  Avg Rs. {avg_r:,.2f}/Qtl",
                })
            return {
                'status': 'ok',
                'interpreted_as': interpreted_as,
                'matched_entities': matched_varieties or matched_parties,
                'answer': f"Year-over-year comparison across {len(years)} fiscal years{(' for ' + ', '.join(matched_varieties)) if matched_varieties else ''}.",
                'cards': cards[:6],
                'columns': ['Fiscal Year', 'Type', 'Orders', 'Bags', 'Quintals', 'Avg Rate (Rs./Qtl)', 'Min Rate', 'Max Rate', 'Amount (Rs.)'],
                'rows': [
                    [
                        r['fiscal_year'], r['mode'].title(), int(r['orders']), round(r['bags'], 0),
                        round(r['qtl'], 2), round(r['amount'] / r['qtl'], 2) if r['qtl'] > 0 else 0.0,
                        round(r['min_rate'], 2) if r['min_rate'] else 0.0,
                        round(r['max_rate'], 2) if r['max_rate'] else 0.0,
                        round(r['amount'], 2),
                    ]
                    for r in cmp_rows
                ],
            }

        # ── 4. JOURNAL EXPENSES ───────────────────────────────────────
        if intent == 'expenses':
            kw_map = {
                'freight': ['freight', 'frieght', 'lorry'],
                'frieght': ['freight', 'frieght', 'lorry'],
                'labour': ['labour', 'labor', 'hamali'],
                'labor': ['labour', 'labor', 'hamali'],
                'hamali': ['hamali', 'labour'],
                'construction': ['construction'],
                'godown': ['godown'],
            }
            matched_kws = []
            for k, terms in kw_map.items():
                if k in q_lower:
                    matched_kws.extend(terms)
            matched_kws = list(dict.fromkeys(matched_kws))

            rem_tokens = [
                t for t in _clean_tokens(q)
                if len(t) >= 3
                and not re.fullmatch(r'\d+', t)
                and t not in {
                    'jan', 'january', 'feb', 'february', 'mar', 'march', 'apr', 'april',
                    'may', 'jun', 'june', 'jul', 'july', 'aug', 'august', 'sep', 'sept',
                    'september', 'oct', 'october', 'nov', 'november', 'dec', 'december',
                    'fy', 'total', 'sum', 'all', 'yoy',
                }
            ]

            j_clauses, j_params = [], []
            if tf['fiscal_year']:
                j_clauses.append("fiscal_year = ?")
                j_params.append(tf['fiscal_year'])
            if tf['date_from']:
                j_clauses.append("tx_date >= ?")
                j_params.append(tf['date_from'])
            if tf['date_to']:
                j_clauses.append("tx_date <= ?")
                j_params.append(tf['date_to'])

            # Filter strictly by Debit/Karchu Account (journal.cr_account)
            if matched_cr:
                ph = ','.join(['?'] * len(matched_cr))
                j_clauses.append(f"cr_account IN ({ph})")
                j_params.extend(matched_cr)
                filter_entities = matched_cr
            elif matched_kws:
                or_parts = []
                for kw in matched_kws:
                    if kw == 'lorry':
                        or_parts.append("(LOWER(cr_account) LIKE ? OR LOWER(details) LIKE ?)")
                        j_params.extend([f"%{kw}%", f"%{kw}%"])
                    else:
                        or_parts.append("LOWER(cr_account) LIKE ?")
                        j_params.append(f"%{kw}%")
                j_clauses.append("(" + " OR ".join(or_parts) + ")")
                filter_entities = matched_kws
            elif rem_tokens:
                or_parts = []
                for tok in rem_tokens:
                    or_parts.append("LOWER(cr_account) LIKE ?")
                    j_params.append(f"%{tok}%")
                j_clauses.append("(" + " OR ".join(or_parts) + ")")
                filter_entities = rem_tokens
            else:
                filter_entities = []

            w_sql = ("WHERE " + " AND ".join(j_clauses)) if j_clauses else ""
            cur.execute(f"SELECT COUNT(*) as cnt, COALESCE(SUM(amount),0) as total FROM journal {w_sql}", j_params)
            agg = cur.fetchone()

            # Also check Rice Sales (orders with mode = 'sales') for matching party (e.g., Cooking)
            s_agg = {'cnt': 0, 'qtl': 0.0, 'amount': 0.0}
            s_clauses, s_params = ["mode = 'sales'"], []
            if matched_parties:
                if tf['fiscal_year']:
                    s_clauses.append("fiscal_year = ?")
                    s_params.append(tf['fiscal_year'])
                if tf['date_from']:
                    s_clauses.append("loaded_date >= ?")
                    s_params.append(tf['date_from'])
                if tf['date_to']:
                    s_clauses.append("loaded_date <= ?")
                    s_params.append(tf['date_to'])
                ph = ','.join(['?'] * len(matched_parties))
                s_clauses.append(f"party IN ({ph})")
                s_params.extend(matched_parties)
                s_where = "WHERE " + " AND ".join(s_clauses)
                cur.execute(
                    f"SELECT COUNT(*) as cnt, COALESCE(SUM(qtl),0) as qtl, COALESCE(SUM(amount),0) as amount FROM orders {s_where}",
                    s_params,
                )
                s_row = cur.fetchone()
                if s_row:
                    s_agg = dict(s_row)
            else:
                s_where = ""

            has_sales = int(s_agg['cnt'] or 0) > 0
            j_total = float(agg['total'] or 0)
            s_total = float(s_agg['amount'] or 0)
            combined_total = j_total + s_total

            cards = [
                {'label': 'Total Debit / Karchu (Journal)', 'value': _fmt_rs(j_total), 'sub': f"{int(agg['cnt'])} entries"},
            ]
            if has_sales:
                cards.append({
                    'label': f"Rice Sales ({', '.join(matched_parties[:2])})",
                    'value': _fmt_rs(s_total),
                    'sub': f"{int(s_agg['cnt'])} orders • {_fmt_qtl(s_agg['qtl'])}",
                })
                cards.append({
                    'label': 'Combined Total',
                    'value': _fmt_rs(combined_total),
                    'sub': 'Journal Karchu + Rice Sales',
                })

            if is_monthly:
                j_m_sql = (w_sql + " AND tx_date != ''") if w_sql else "WHERE tx_date != ''"
                cur.execute(f"""
                    SELECT substr(tx_date, 1, 7) as ym, COUNT(*) as cnt, COALESCE(SUM(amount),0) as total
                    FROM journal {j_m_sql}
                    GROUP BY ym ORDER BY ym DESC
                """, j_params)
                j_monthly = {r['ym']: {'cnt': int(r['cnt']), 'amount': float(r['total'] or 0)} for r in cur.fetchall() if r['ym']}

                s_monthly = {}
                if has_sales:
                    s_m_sql = s_where + " AND loaded_date != ''"
                    cur.execute(f"""
                        SELECT substr(loaded_date, 1, 7) as ym, COUNT(*) as cnt,
                               COALESCE(SUM(qtl),0) as qtl, COALESCE(SUM(amount),0) as total
                        FROM orders {s_m_sql}
                        GROUP BY ym ORDER BY ym DESC
                    """, s_params)
                    s_monthly = {
                        r['ym']: {'cnt': int(r['cnt']), 'qtl': float(r['qtl'] or 0), 'amount': float(r['total'] or 0)}
                        for r in cur.fetchall() if r['ym']
                    }

                all_yms = sorted(set(j_monthly.keys()) | set(s_monthly.keys()), reverse=True)

                def _fmt_ym(ym):
                    try:
                        return datetime.strptime(ym + '-01', '%Y-%m-%d').strftime('%b %Y')
                    except Exception:
                        return ym

                if has_sales:
                    columns = ['Month', 'Karchu Entries', 'Karchu Amount (Rs.)', 'Rice Sales Orders', 'Rice Sales Qtl', 'Rice Sales Amount (Rs.)', 'Combined Total (Rs.)']
                    rows = []
                    for ym in all_yms:
                        jm = j_monthly.get(ym, {'cnt': 0, 'amount': 0.0})
                        sm = s_monthly.get(ym, {'cnt': 0, 'qtl': 0.0, 'amount': 0.0})
                        rows.append([
                            _fmt_ym(ym),
                            jm['cnt'],
                            round(jm['amount'], 2),
                            sm['cnt'],
                            round(sm['qtl'], 2),
                            round(sm['amount'], 2),
                            round(jm['amount'] + sm['amount'], 2),
                        ])
                    answer = (
                        f"Monthly Debit/Karchu totaling {_fmt_rs(j_total)} ({int(agg['cnt'])} entries) "
                        f"+ Rice Sales {_fmt_rs(s_total)} ({int(s_agg['cnt'])} orders, {_fmt_qtl(s_agg['qtl'])}) "
                        f"= {_fmt_rs(combined_total)} across {len(all_yms)} months ({tf['label']})."
                    )
                else:
                    columns = ['Month', 'Karchu Entries', 'Karchu Amount (Rs.)']
                    rows = []
                    for ym in all_yms:
                        jm = j_monthly.get(ym, {'cnt': 0, 'amount': 0.0})
                        rows.append([_fmt_ym(ym), jm['cnt'], round(jm['amount'], 2)])
                    answer = f"Found {int(agg['cnt'])} Debit/Karchu journal entries totaling {_fmt_rs(j_total)} across {len(all_yms)} months ({tf['label']})."

                return {
                    'status': 'ok',
                    'interpreted_as': interpreted_as,
                    'matched_entities': filter_entities,
                    'answer': answer,
                    'cards': cards,
                    'columns': columns,
                    'rows': rows,
                }

            cur.execute(f"""
                SELECT fiscal_year, tx_date, dr_account, cr_account, amount, details
                FROM journal {w_sql}
                ORDER BY tx_date DESC LIMIT 100
            """, j_params)
            j_rows = [dict(r) for r in cur.fetchall()]

            if has_sales:
                cur.execute(f"""
                    SELECT fiscal_year, loaded_date, bill_no, party, variety, qtl, amount
                    FROM orders {s_where}
                    ORDER BY loaded_date DESC LIMIT 100
                """, s_params)
                s_rows = [dict(r) for r in cur.fetchall()]

                combined_rows = []
                for r in j_rows:
                    combined_rows.append((
                        r['tx_date'] or '',
                        ['Journal (Karchu)', r['fiscal_year'], r['tx_date'], r['dr_account'], r['cr_account'], 0.0, round(r['amount'], 2), r['details']],
                    ))
                for r in s_rows:
                    combined_rows.append((
                        r['loaded_date'] or '',
                        ['Rice Sales', r['fiscal_year'], r['loaded_date'], r['party'], r['variety'], round(r['qtl'] or 0, 2), round(r['amount'] or 0, 2), f"Bill {r['bill_no']}" if r['bill_no'] else ''],
                    ))
                combined_rows.sort(key=lambda x: x[0], reverse=True)
                columns = ['Source', 'FY', 'Date', 'Dr / Party', 'Cr (Karchu) / Variety', 'Qtl', 'Amount (Rs.)', 'Details / Bill']
                rows = [item[1] for item in combined_rows]
                answer = (
                    f"Found {int(agg['cnt'])} Debit/Karchu entries totaling {_fmt_rs(j_total)} "
                    f"and {int(s_agg['cnt'])} Rice Sales orders totaling {_fmt_rs(s_total)} ({_fmt_qtl(s_agg['qtl'])}) "
                    f"— Combined {_fmt_rs(combined_total)} ({tf['label']})."
                )
            else:
                columns = ['FY', 'Date', 'Dr Account (Jama)', 'Cr Account (Karchu)', 'Amount (Rs.)', 'Details']
                rows = [
                    [r['fiscal_year'], r['tx_date'], r['dr_account'], r['cr_account'], round(r['amount'], 2), r['details']]
                    for r in j_rows
                ]
                answer = f"Found {int(agg['cnt'])} Debit/Karchu journal entries totaling {_fmt_rs(j_total)} ({tf['label']})."

            return {
                'status': 'ok',
                'interpreted_as': interpreted_as,
                'matched_entities': filter_entities,
                'answer': answer,
                'cards': cards,
                'columns': columns,
                'rows': rows,
            }

        # ── 5. TOP RANKINGS ───────────────────────────────────────────
        if intent == 'top':
            clauses, params = _where_clauses()
            where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
            group_col = 'broker' if re.search(r'\bbroker', q_lower) else ('variety' if matched_varieties or re.search(r'\bvariet', q_lower) else 'party')
            order_col = 'qtl' if re.search(r'\b(qtl|quintal|volume|bags)\b', q_lower) else 'amount'

            if group_col == 'variety':
                if matched_varieties:
                    ph = ','.join(['?'] * len(matched_varieties))
                    clauses.append(f"variety IN ({ph})")
                    params.extend(matched_varieties)
                where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
                cur.execute(f"""
                    SELECT variety as name, mode, COUNT(DISTINCT fiscal_year || ':' || io_id) as orders,
                           COALESCE(SUM(qtl),0) as qtl, COALESCE(SUM(amount),0) as amount
                    FROM order_items {where_sql}
                    GROUP BY variety, mode
                    ORDER BY {order_col} DESC LIMIT ?
                """, (*params, limit_n))
                rows = [dict(r) for r in cur.fetchall()]
                return {
                    'status': 'ok',
                    'interpreted_as': interpreted_as,
                    'matched_entities': [],
                    'answer': f"Top {len(rows)} varieties by {order_col} ({tf['label']}).",
                    'cards': [],
                    'columns': ['Variety', 'Type', 'Orders', 'Quintals', 'Avg Rate', 'Amount (Rs.)'],
                    'rows': [
                        [r['name'], r['mode'].title(), int(r['orders']), round(r['qtl'], 2), round(r['amount'] / r['qtl'], 2) if r['qtl'] > 0 else 0.0, round(r['amount'], 2)]
                        for r in rows
                    ],
                }

            cur.execute(f"""
                SELECT {group_col} as name, COUNT(*) as orders,
                       COALESCE(SUM(qtl),0) as qtl, COALESCE(SUM(amount),0) as amount,
                       COALESCE(SUM(paid),0) as paid, COALESCE(SUM(balance),0) as balance
                FROM orders
                {where_sql} {"AND" if where_sql else "WHERE"} {group_col} != '—' AND {group_col} != ''
                GROUP BY {group_col}
                ORDER BY {order_col} DESC
                LIMIT ?
            """, (*params, limit_n))
            rows = [dict(r) for r in cur.fetchall()]
            return {
                'status': 'ok',
                'interpreted_as': interpreted_as,
                'matched_entities': [],
                'answer': f"Top {len(rows)} {group_col}s by {order_col} ({tf['label']}).",
                'cards': [
                    {'label': f"#1 {rows[0]['name']}", 'value': _fmt_rs(rows[0]['amount']), 'sub': _fmt_qtl(rows[0]['qtl'])}
                ] if rows else [],
                'columns': [group_col.title(), 'Orders', 'Quintals', 'Total Value (Rs.)', 'Paid (Rs.)', 'Pending (Rs.)'],
                'rows': [
                    [r['name'], int(r['orders']), round(r['qtl'], 2), round(r['amount'], 2), round(r['paid'], 2), round(r['balance'], 2)]
                    for r in rows
                ],
            }

        # ── 6. PRICING & VOLUME TOTALS (DEFAULT / ITEM-LEVEL) ─────────
        clauses, params = _where_clauses()
        if matched_varieties:
            ph = ','.join(['?'] * len(matched_varieties))
            clauses.append(f"variety IN ({ph})")
            params.extend(matched_varieties)

        where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        cur.execute(f"""
            SELECT mode, variety,
                   COUNT(DISTINCT fiscal_year || ':' || io_id) as orders,
                   COALESCE(SUM(bags),0) as bags,
                   COALESCE(SUM(qtl),0) as qtl,
                   COALESCE(SUM(amount),0) as amount,
                   MIN(CASE WHEN rate > 0 THEN rate ELSE NULL END) as min_rate,
                   MAX(CASE WHEN rate > 0 THEN rate ELSE NULL END) as max_rate
            FROM order_items
            {where_sql}
            GROUP BY mode, variety
            ORDER BY amount DESC
        """, params)
        summary_rows = [dict(r) for r in cur.fetchall()]

        total_orders = sum(int(r['orders']) for r in summary_rows)
        total_bags = sum(r['bags'] for r in summary_rows)
        total_qtl = sum(r['qtl'] for r in summary_rows)
        total_amt = sum(r['amount'] for r in summary_rows)
        overall_avg = round(total_amt / total_qtl, 2) if total_qtl > 0 else 0.0

        if not summary_rows:
            return {
                'status': 'ok',
                'interpreted_as': interpreted_as,
                'matched_entities': matched_parties or matched_varieties,
                'answer': f"No matching records found for {tf['label']}. Try adjusting the party/variety name or date range.",
                'cards': [], 'columns': [], 'rows': [],
                'suggestions': [
                    "Total Paddy KNM purchased this year",
                    "Compare Paddy KNM price this year vs last year",
                    "Top 5 vendors by spend",
                    "Pending purchase balances",
                ]
            }

        return {
            'status': 'ok',
            'interpreted_as': interpreted_as,
            'matched_entities': matched_parties or matched_brokers or matched_varieties,
            'answer': (
                f"Across {total_orders} matching item lines ({tf['label']}): "
                f"Total Volume {_fmt_qtl(total_qtl)} ({total_bags:,.0f} bags), "
                f"Total Value {_fmt_rs(total_amt)}, Weighted Avg Rate Rs. {overall_avg:,.2f}/Qtl."
            ),
            'cards': [
                {'label': 'Total Value', 'value': _fmt_rs(total_amt), 'sub': f"{total_orders} matching orders"},
                {'label': 'Total Volume', 'value': _fmt_qtl(total_qtl), 'sub': f"{total_bags:,.0f} bags"},
                {'label': 'Weighted Avg Rate', 'value': f"Rs. {overall_avg:,.2f} / Qtl", 'sub': tf['label']},
            ],
            'columns': ['Type', 'Variety', 'Orders', 'Bags', 'Quintals', 'Avg Rate (Rs./Qtl)', 'Min Rate', 'Max Rate', 'Amount (Rs.)'],
            'rows': [
                [
                    r['mode'].title(), r['variety'], int(r['orders']), round(r['bags'], 0),
                    round(r['qtl'], 2), round(r['amount'] / r['qtl'], 2) if r['qtl'] > 0 else 0.0,
                    round(r['min_rate'], 2) if r['min_rate'] else 0.0,
                    round(r['max_rate'], 2) if r['max_rate'] else 0.0,
                    round(r['amount'], 2),
                ]
                for r in summary_rows[:100]
            ],
        }
    finally:
        conn.close()
