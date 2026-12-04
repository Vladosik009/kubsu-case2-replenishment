"""Exact time-expanded network flow solver for Case 2 (warehouse replenishment)."""

from collections import deque
from service.flow import Dinic, MinCostFlow, INF

try:
    import numpy as np
    import highspy
    from ortools.graph.python import max_flow as _or_mf
    HAS_ORTOOLS = True
    HAS_HIGHS = True
except ImportError:
    HAS_ORTOOLS = False
    HAS_HIGHS = False


class TerminalTargetInfeasible(Exception):
    """Raised when R8 terminal stock targets cannot be satisfied (HTTP 422)."""


def _wday(day: int) -> int:
    return (day - 1) % 7 + 1


def _compute_targets(nodes_by_id, lanes, weekly_plan, skus, cover_days: int):
    """R8: ceil(cover_days * (week5 + week6) / 14) summed over subtree."""
    children = {}
    for ln in lanes:
        children.setdefault(ln["from"], []).append(ln["to"])

    stores_below_cache = {}

    def stores_below(nid: str) -> list[str]:
        if nid in stores_below_cache:
            return stores_below_cache[nid]
        seen = set()
        stack = [nid]
        out = []
        while stack:
            cur = stack.pop()
            if cur in seen:
                continue
            seen.add(cur)
            if nodes_by_id[cur]["type"] == "store":
                out.append(cur)
            else:
                for ch in children.get(cur, ()):
                    stack.append(ch)
        stores_below_cache[nid] = out
        return out

    weekly = {}
    for r in weekly_plan:
        w = r["week"]
        if w == 5 or w == 6:
            key = (r["store"], r["sku"])
            weekly[key] = weekly.get(key, 0) + r["qty"]

    targets = {}
    if cover_days == 0:
        return targets
    for nid in nodes_by_id:
        sb = stores_below(nid)
        for sku in skus:
            total = sum(weekly.get((s, sku), 0) for s in sb)
            if total > 0:
                targets[(nid, sku)] = -((-cover_days * total) // 14)
    return targets


def _compute_reachability(
    D: int,
    node_list: list[dict],
    node_idx: dict[str, int],
    lanes_by_from: list[list[dict]],
    init_by_node: list[int],
    supply_by_frc_week: dict[tuple[int, int], int],
    use_calendar: bool = True,
    use_closed: bool = True,
) -> list[bool]:
    """Return list[bool] of length V indicating if (v, d, end) is reachable for any d in 1..D."""
    V = len(node_list)
    total_states = V * D * 2
    visited = [False] * total_states
    q = deque()

    for vi in range(V):
        if init_by_node[vi] > 0:
            st = (vi * D) * 2
            visited[st] = True
            q.append(st)

    for (fi, w), qty in supply_by_frc_week.items():
        if qty <= 0:
            continue
        d_start = 7 * (w - 1) + 1
        d_end = min(7 * w, D)
        for d in range(d_start, d_end + 1):
            st = (fi * D + (d - 1)) * 2 + 1
            if not visited[st]:
                visited[st] = True
                q.append(st)

    reached_store = [False] * V
    while q:
        st = q.popleft()
        phase = st & 1
        tmp = st >> 1
        d0 = tmp % D
        vi = tmp // D
        day = d0 + 1

        if phase == 0:
            # (v, d, start) -> (v, d, end)
            end_st = st + 1
            if not visited[end_st]:
                visited[end_st] = True
                q.append(end_st)
            # Shipments from (v, d, start)
            for ln in lanes_by_from[vi]:
                if use_calendar and _wday(day) not in ln["ship_set"]:
                    continue
                arr = day + ln["lead_days"]
                if arr > D:
                    continue
                to_i = ln["to_idx"]
                if use_closed and arr in ln["to_closed"]:
                    continue
                arr_st = (to_i * D + (arr - 1)) * 2 + 1
                if not visited[arr_st]:
                    visited[arr_st] = True
                    q.append(arr_st)
        else:
            reached_store[vi] = True
            if day < D:
                nxt_st = (vi * D + (d0 + 1)) * 2
                if not visited[nxt_st]:
                    visited[nxt_st] = True
                    q.append(nxt_st)

    return reached_store


def _solve_sku(
    sku: str,
    D: int,
    node_list: list[dict],
    node_idx: dict[str, int],
    lanes_by_from: list[list[dict]],
    hold_cost: dict[str, int],
    init_by_node: list[int],
    demand_by_store_day: dict[int, list[tuple[int, int]]],
    supply_by_frc_week: dict[tuple[int, int], int],
    targets_by_node: list[int],
):
    V = len(node_list)

    # Check store capacity_units >= target (R9)
    for vi, nd in enumerate(node_list):
        if nd["type"] == "store":
            cap = nd.get("capacity_units")
            if cap is not None and cap < targets_by_node[vi]:
                raise TerminalTargetInfeasible(
                    f"capacity_units < terminal target at {nd['id']} for {sku}"
                )

    plan_by_store = {
        vi: sum(qty for _, qty in days_list)
        for vi, days_list in demand_by_store_day.items()
    }
    demand_stores = [vi for vi, p in plan_by_store.items() if p > 0]

    # Active supply weeks within 1..D
    active_supply = [
        (fi, w, qty)
        for (fi, w), qty in sorted(supply_by_frc_week.items())
        if qty > 0 and 7 * (w - 1) + 1 <= D
    ]

    # Node layout:
    # 0: SRC, 1: SINK, 2: SS, 3: TT
    # 4 .. 4 + 2*V*D - 1: (vi, d0, phase)
    base_nd = 4
    supply_offset = base_nd + 2 * V * D
    sale_offset = supply_offset + len(active_supply)
    sale_idx_by_store = {vi: sale_offset + idx for idx, vi in enumerate(demand_stores)}
    total_nodes = sale_offset + len(demand_stores)

    SRC, SINK, SS, TT = 0, 1, 2, 3

    # Pre-build static graph edges for check_feasible: (u, v, cap)
    static_edges: list[tuple[int, int, int]] = [(SINK, SRC, INF)]
    base_excess = [0] * total_nodes

    for vi in range(V):
        qty = init_by_node[vi]
        if qty > 0:
            st = base_nd + (vi * D) * 2
            base_excess[st] += qty
            base_excess[SRC] -= qty

    for idx, (fi, w, qty) in enumerate(active_supply):
        sw_node = supply_offset + idx
        static_edges.append((SRC, sw_node, qty))
        d_start = 7 * (w - 1) + 1
        d_end = min(7 * w, D)
        for d in range(d_start, d_end + 1):
            end_v = base_nd + (fi * D + (d - 1)) * 2 + 1
            static_edges.append((sw_node, end_v, INF))

    for vi, nd in enumerate(node_list):
        is_store = nd["type"] == "store"
        cap_u = nd.get("capacity_units") if is_store else None
        hold_cap = cap_u if cap_u is not None else INF
        lns = lanes_by_from[vi]
        for d0 in range(D):
            day = d0 + 1
            st_v = base_nd + (vi * D + d0) * 2
            en_v = st_v + 1
            static_edges.append((st_v, en_v, INF))
            if d0 + 1 < D:
                nxt_st = base_nd + (vi * D + (d0 + 1)) * 2
                static_edges.append((en_v, nxt_st, hold_cap))
            else:
                tgt = targets_by_node[vi]
                if hold_cap < tgt:
                    raise TerminalTargetInfeasible(f"Terminal targets infeasible for {sku}")
                if tgt > 0:
                    base_excess[en_v] -= tgt
                    base_excess[SINK] += tgt
                if hold_cap > tgt:
                    static_edges.append((en_v, SINK, hold_cap - tgt))

            wday = (day - 1) % 7 + 1
            for ln in lns:
                if wday not in ln["ship_set"]:
                    continue
                arr = day + ln["lead_days"]
                if arr > D or arr in ln["to_closed"]:
                    continue
                arr_en = base_nd + (ln["to_idx"] * D + (arr - 1)) * 2 + 1
                static_edges.append((st_v, arr_en, INF))

    for vi in demand_stores:
        s_node = sale_idx_by_store[vi]
        for d0, qty in demand_by_store_day[vi]:
            en_v = base_nd + (vi * D + d0) * 2 + 1
            static_edges.append((en_v, s_node, qty))

    part_set_cache = {}

    if HAS_ORTOOLS:
        smf = _or_mf.SimpleMaxFlow()
        smf.add_arcs_with_capacity(
            np.array([u for u, _, _ in static_edges], dtype=np.int32),
            np.array([v for _, v, _ in static_edges], dtype=np.int32),
            np.array([c for _, _, c in static_edges], dtype=np.int64),
        )
        base_need = 0
        for v_id, ex in enumerate(base_excess):
            if ex > 0:
                smf.add_arc_with_capacity(SS, v_id, ex)
                base_need += ex
            elif ex < 0:
                smf.add_arc_with_capacity(v_id, TT, -ex)

        # Dynamic arcs for demand_stores: s_node->SINK, s_node->TT, and SS->SINK
        dyn_u = []
        dyn_v = []
        for vi in demand_stores:
            s_node = sale_idx_by_store[vi]
            dyn_u.append(s_node)
            dyn_v.append(SINK)
            dyn_u.append(s_node)
            dyn_v.append(TT)
        dyn_u.append(SS)
        dyn_v.append(SINK)
        dyn_arcs = smf.add_arcs_with_capacity(
            np.array(dyn_u, dtype=np.int32),
            np.array(dyn_v, dtype=np.int32),
            np.zeros(len(dyn_u), dtype=np.int64),
        )
        dyn_arcs_arr = np.array(dyn_arcs, dtype=np.int32)

    def check_feasible(t_permille: int, participating: list[int]) -> bool:
        key_p = len(participating)
        if key_p not in part_set_cache:
            part_set_cache[key_p] = set(participating)
        part_set = part_set_cache[key_p]

        if HAS_ORTOOLS:
            dyn_caps = [0] * (2 * len(demand_stores) + 1)
            lb_sum = 0
            for idx, vi in enumerate(demand_stores):
                p_total = plan_by_store[vi]
                lb = -((-t_permille * p_total) // 1000) if (t_permille > 0 and vi in part_set) else 0
                dyn_caps[2 * idx] = p_total - lb
                dyn_caps[2 * idx + 1] = lb
                lb_sum += lb
            dyn_caps[-1] = lb_sum
            smf.set_arcs_capacity(dyn_arcs_arr, np.array(dyn_caps, dtype=np.int64))
            status = smf.solve(SS, TT)
            return status == smf.OPTIMAL and smf.optimal_flow() == (base_need + lb_sum)

        excess = base_excess[:]
        eu: list[int] = []
        ev: list[int] = []
        ec: list[int] = []
        for vi in demand_stores:
            s_node = sale_idx_by_store[vi]
            p_total = plan_by_store[vi]
            lb = -((-t_permille * p_total) // 1000) if (t_permille > 0 and vi in part_set) else 0
            if lb > 0:
                excess[s_node] -= lb
                excess[SINK] += lb
            if p_total > lb:
                eu.append(s_node)
                ev.append(SINK)
                ec.append(p_total - lb)

        need = 0
        for v_id, ex in enumerate(excess):
            if ex > 0:
                eu.append(SS)
                ev.append(v_id)
                ec.append(ex)
                need += ex
            elif ex < 0:
                eu.append(v_id)
                ev.append(TT)
                ec.append(-ex)

        dinic = Dinic(total_nodes)
        for u, v, c in static_edges:
            dinic.add_edge(u, v, c)
        for u, v, c in zip(eu, ev, ec):
            dinic.add_edge(u, v, c)
        return dinic.max_flow(SS, TT) == need

    # Step 0: Check terminal target feasibility (R9)
    if not check_feasible(0, ()):
        raise TerminalTargetInfeasible(f"Terminal targets infeasible for {sku}")

    # Reachability for participating stores (R10)
    reached = _compute_reachability(
        D, node_list, node_idx, lanes_by_from, init_by_node, supply_by_frc_week,
        use_calendar=True, use_closed=True,
    )
    participating = [vi for vi in demand_stores if reached[vi]]

    if not participating:
        t_star = 1000
    else:
        if check_feasible(1000, participating):
            t_star = 1000
        else:
            lo, hi = 0, 999
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if check_feasible(mid, participating):
                    lo = mid
                else:
                    hi = mid - 1
            t_star = lo

    # Step 2-4: Min-Cost Flow for Priority (R11), Cost (R12), Later-is-better (R13)
    total_init = sum(init_by_node)
    total_sup = sum(q for _, _, q in active_supply)
    F_total = total_init + total_sup

    # Fast path if no stock at all
    if F_total == 0:
        sales_out = {vi: 0 for vi in demand_stores}
        return t_star, [], sales_out, {}, 0, 0, reached, participating

    max_tariff = max(
        (ln["tariff"] for lns in lanes_by_from for ln in lns), default=0
    )
    max_hold = max(hold_cost.values(), default=0)
    max_unit_cost = 2 * max_tariff + D * max_hold
    W_day = 1
    W_cost = 2 * D * F_total + 1
    W_prio = W_cost * (max_unit_cost * F_total + 1)

    use_highs = HAS_HIGHS and (3 * W_prio * max(1, F_total) < (1 << 50))

    if use_highs:
        mu: list[int] = []
        mv: list[int] = []
        mc: list[int] = []
        mw: list[int] = []
        def add_mcf_edge(u: int, v: int, c: int, w: int) -> int:
            idx = len(mu)
            mu.append(u)
            mv.append(v)
            mc.append(c)
            mw.append(w)
            return idx
    else:
        mcf = MinCostFlow(total_nodes)
        def add_mcf_edge(u: int, v: int, c: int, w: int) -> int:
            return mcf.add_edge(u, v, c, w)

    excess = [0] * total_nodes
    if not use_highs:
        add_mcf_edge(SINK, SRC, INF, 0)

    # Init stock (forced)
    for vi in range(V):
        qty = init_by_node[vi]
        if qty > 0:
            st = base_nd + (vi * D) * 2
            excess[st] += qty
            excess[SRC] -= qty

    # Supply weeks (forced out of SRC; unused goes to SINK with cost 3*W_prio)
    for idx, (fi, w, qty) in enumerate(active_supply):
        sw_node = supply_offset + idx
        excess[sw_node] += qty
        excess[SRC] -= qty
        add_mcf_edge(sw_node, SINK, INF, 3 * W_prio)
        d_start = 7 * (w - 1) + 1
        d_end = min(7 * w, D)
        for d in range(d_start, d_end + 1):
            end_v = base_nd + (fi * D + (d - 1)) * 2 + 1
            add_mcf_edge(sw_node, end_v, INF, 0)

    ship_edges = []  # (edge_idx, from_id, to_id, day, tariff)
    term_edges = []  # (edge_idx, node_id, lb, hold_c)
    hold_edges = []  # (edge_idx, hold_c)

    for vi, nd in enumerate(node_list):
        ntype = nd["type"]
        hc = hold_cost.get(ntype, 0)
        is_store = ntype == "store"
        cap_u = nd.get("capacity_units") if is_store else None
        hold_cap = cap_u if cap_u is not None else INF
        lns = lanes_by_from[vi]

        for d0 in range(D):
            day = d0 + 1
            st_v = base_nd + (vi * D + d0) * 2
            en_v = st_v + 1
            add_mcf_edge(st_v, en_v, INF, 0)

            if d0 + 1 < D:
                nxt_st = base_nd + (vi * D + (d0 + 1)) * 2
                e_hold = add_mcf_edge(en_v, nxt_st, hold_cap, hc * W_cost)
                if hc > 0:
                    hold_edges.append((e_hold, hc))
            else:
                tgt = targets_by_node[vi]
                if tgt > 0:
                    excess[en_v] -= tgt
                    excess[SINK] += tgt
                e_term = None
                if hold_cap > tgt:
                    e_term = add_mcf_edge(
                        en_v, SINK, hold_cap - tgt, 3 * W_prio + hc * W_cost
                    )
                term_edges.append((e_term, nd["id"], tgt, hc))

            wday = (day - 1) % 7 + 1
            for ln in lns:
                if wday not in ln["ship_set"]:
                    continue
                arr = day + ln["lead_days"]
                if arr > D or arr in ln["to_closed"]:
                    continue
                arr_en = base_nd + (ln["to_idx"] * D + (arr - 1)) * 2 + 1
                t_cost = ln["tariff"]
                e_ship = add_mcf_edge(
                    st_v, arr_en, INF, t_cost * W_cost + day * W_day
                )
                ship_edges.append((e_ship, nd["id"], ln["to_id"], day, t_cost))

    part_set = set(participating)
    sale_edges = []  # (vi, e_sale, lb)
    for vi in demand_stores:
        s_node = sale_idx_by_store[vi]
        prio = node_list[vi].get("priority", 1)
        for d0, qty in demand_by_store_day[vi]:
            en_v = base_nd + (vi * D + d0) * 2 + 1
            add_mcf_edge(en_v, s_node, qty, 0)
        p_total = plan_by_store[vi]
        lb = -((-t_star * p_total) // 1000) if (t_star > 0 and vi in part_set) else 0
        if lb > 0:
            excess[s_node] -= lb
            excess[SINK] += lb
        e_sale = None
        if p_total > lb:
            e_sale = add_mcf_edge(
                s_node, SINK, p_total - lb, (3 - prio) * W_prio
            )
        sale_edges.append((vi, e_sale, lb))

    if use_highs:
        h = highspy.Highs()
        h.silent()
        h.setOptionValue("threads", 1)
        h.setOptionValue("solver", "simplex")
        h.setOptionValue("presolve", "off")
        rhs = np.zeros(total_nodes, dtype=np.float64)
        for v_id in range(2, total_nodes):
            if excess[v_id] != 0:
                rhs[v_id] = float(excess[v_id])
        rhs[SINK] = float(excess[SINK] + excess[SRC])
        h.addRows(total_nodes, rhs, rhs, 0, np.empty(0, dtype=np.int32), np.empty(0, dtype=np.int32), np.empty(0, dtype=np.float64))

        num_col = len(mu)
        costs_arr = np.array(mw, dtype=np.float64)
        lower_arr = np.zeros(num_col, dtype=np.float64)
        upper_arr = np.array(mc, dtype=np.float64)
        upper_arr[upper_arr >= INF] = float(F_total)
        starts_arr = np.arange(0, 2 * num_col, 2, dtype=np.int32)
        indices_arr = np.empty(2 * num_col, dtype=np.int32)
        indices_arr[0::2] = mu
        indices_arr[1::2] = mv
        values_arr = np.tile(np.array([1.0, -1.0], dtype=np.float64), num_col)

        h.addCols(num_col, costs_arr, lower_arr, upper_arr, 2 * num_col, starts_arr, indices_arr, values_arr)
        h.run()
        col_val = h.getSolution().col_value
        def get_flow(e_idx: int) -> int:
            return int(round(col_val[e_idx]))
    else:
        for v_id in range(total_nodes):
            ex = excess[v_id]
            if ex > 0:
                add_mcf_edge(SS, v_id, ex, 0)
            elif ex < 0:
                add_mcf_edge(v_id, TT, -ex, 0)
        mcf.min_cost_flow(SS, TT)
        mcf_cap = mcf.cap
        def get_flow(e_idx: int) -> int:
            return mcf_cap[e_idx ^ 1]

    shipments_out = []
    transport_kopecks = 0
    for e_idx, u_id, v_id, day, t_cost in ship_edges:
        flow = get_flow(e_idx)
        if flow > 0:
            shipments_out.append({
                "from": u_id,
                "to": v_id,
                "sku": sku,
                "day": day,
                "units": flow,
            })
            transport_kopecks += flow * t_cost

    holding_kopecks = 0
    for e_idx, hc in hold_edges:
        holding_kopecks += get_flow(e_idx) * hc

    term_out = {}
    for e_idx, nid, tgt, hc in term_edges:
        flow = tgt + (get_flow(e_idx) if e_idx is not None else 0)
        if flow > 0:
            term_out[nid] = flow
            holding_kopecks += flow * hc

    sales_out = {}
    for vi, e_idx, lb in sale_edges:
        sales_out[vi] = lb + (get_flow(e_idx) if e_idx is not None else 0)

    return (
        t_star,
        shipments_out,
        sales_out,
        term_out,
        transport_kopecks,
        holding_kopecks,
        reached,
        participating,
    )


def _pick_reason(
    vi: int,
    sku: str,
    D: int,
    node_list: list[dict],
    node_idx: dict[str, int],
    lanes_by_from: list[list[dict]],
    init_by_node: list[int],
    supply_by_frc_week: dict[tuple[int, int], int],
    reached: list[bool],
    targets_by_node: list[int],
    total_stock: int,
    total_demand: int,
    fairness: int,
    num_participating: int,
) -> str:
    if not reached[vi]:
        r_no_cal_no_closed = _compute_reachability(
            D, node_list, node_idx, lanes_by_from, init_by_node, supply_by_frc_week,
            use_calendar=False, use_closed=False,
        )
        if not r_no_cal_no_closed[vi]:
            return "LEAD_TIME"
        r_with_cal_no_closed = _compute_reachability(
            D, node_list, node_idx, lanes_by_from, init_by_node, supply_by_frc_week,
            use_calendar=True, use_closed=False,
        )
        if r_with_cal_no_closed[vi]:
            return "CLOSED_DAY"
        return "SHIP_CALENDAR"

    nd = node_list[vi]
    cap_u = nd.get("capacity_units")
    if cap_u is not None and cap_u == 0:
        return "STORE_CAPACITY"

    total_tgt = sum(targets_by_node)
    if total_tgt > 0 and total_stock >= total_demand and total_stock < total_demand + total_tgt:
        return "TERMINAL_TARGET"

    if total_stock < total_demand:
        if num_participating > 1 and fairness < 1000:
            return "FAIRNESS_SHORTFALL"
        return "NO_UPSTREAM_STOCK"

    if cap_u is not None:
        return "STORE_CAPACITY"

    return "FAIRNESS_SHORTFALL"


def plan(instance: dict) -> dict:
    """Compute optimal deterministic replenishment plan."""
    D = instance.get("horizon_days", 28)
    cover_days = instance.get("cover_days", 7)
    hold_cost = instance.get("hold_cost_per_unit_day", {})
    hold_cost_norm = {
        "frc": int(hold_cost.get("frc", 0)),
        "rc": int(hold_cost.get("rc", 0)),
        "store": int(hold_cost.get("store", 0)),
    }

    node_list = sorted(instance.get("nodes", []), key=lambda x: x["id"])
    node_idx = {nd["id"]: i for i, nd in enumerate(node_list)}
    nodes_by_id = {nd["id"]: nd for nd in node_list}
    V = len(node_list)

    lanes_raw = instance.get("lanes", [])
    lanes_by_from: list[list[dict]] = [[] for _ in range(V)]
    for ln in lanes_raw:
        u_i = node_idx[ln["from"]]
        v_i = node_idx[ln["to"]]
        to_nd = node_list[v_i]
        ship_days = ln.get("ship_weekdays")
        ship_set = set(ship_days) if ship_days is not None else {1, 2, 3, 4, 5, 6, 7}
        to_closed = set(to_nd.get("closed_days", []))
        lanes_by_from[u_i].append({
            "to_id": ln["to"],
            "to_idx": v_i,
            "lead_days": ln["lead_days"],
            "tariff": ln["tariff_per_unit"],
            "ship_set": ship_set,
            "to_closed": to_closed,
        })

    skus = sorted({s["sku"] for s in instance.get("skus", [])})

    # Aggregate inputs per SKU
    init_agg: dict[str, list[int]] = {k: [0] * V for k in skus}
    for r in instance.get("init_stock", []):
        k = r["sku"]
        if k in init_agg:
            init_agg[k][node_idx[r["node"]]] += r["qty"]

    demand_agg: dict[str, dict[tuple[int, int], int]] = {k: {} for k in skus}
    for r in instance.get("demand", []):
        k = r["sku"]
        if k in demand_agg and r["qty"] > 0:
            key = (node_idx[r["store"]], r["day"] - 1)
            demand_agg[k][key] = demand_agg[k].get(key, 0) + r["qty"]

    supply_agg: dict[str, dict[tuple[int, int], int]] = {k: {} for k in skus}
    for r in instance.get("supply_cap", []):
        k = r["sku"]
        if k in supply_agg and r["qty"] > 0:
            key = (node_idx[r["frc"]], r["week"])
            supply_agg[k][key] = supply_agg[k].get(key, 0) + r["qty"]

    targets = _compute_targets(
        nodes_by_id, lanes_raw, instance.get("weekly_plan", []), skus, cover_days
    )

    fairness_permille = {}
    all_shipments = []
    all_sales = []
    all_terminal = []
    all_reasons = []
    total_transport = 0
    total_holding = 0

    for sku in skus:
        demand_by_store_day: dict[int, list[tuple[int, int]]] = {}
        for (vi, d0), qty in demand_agg[sku].items():
            demand_by_store_day.setdefault(vi, []).append((d0, qty))

        targets_by_node = [targets.get((node_list[vi]["id"], sku), 0) for vi in range(V)]

        (
            t_star,
            shipments_out,
            sales_out,
            term_out,
            tr_kop,
            hd_kop,
            reached,
            participating,
        ) = _solve_sku(
            sku=sku,
            D=D,
            node_list=node_list,
            node_idx=node_idx,
            lanes_by_from=lanes_by_from,
            hold_cost=hold_cost_norm,
            init_by_node=init_agg[sku],
            demand_by_store_day=demand_by_store_day,
            supply_by_frc_week=supply_agg[sku],
            targets_by_node=targets_by_node,
        )

        fairness_permille[sku] = t_star
        all_shipments.extend(shipments_out)
        total_transport += tr_kop
        total_holding += hd_kop

        for nid, qty in term_out.items():
            all_terminal.append({"node": nid, "sku": sku, "qty": qty})

        total_stock = sum(init_agg[sku]) + sum(
            q for (_, w), q in supply_agg[sku].items() if 7 * (w - 1) + 1 <= D
        )
        total_demand = sum(demand_agg[sku].values())

        for vi, days_list in demand_by_store_day.items():
            p = sum(q for _, q in days_list)
            if p <= 0:
                continue
            sold = sales_out.get(vi, 0)
            unmet = p - sold
            st_id = node_list[vi]["id"]
            all_sales.append({
                "store": st_id,
                "sku": sku,
                "plan": p,
                "sold": sold,
                "unmet": unmet,
            })
            if unmet > 0:
                code = _pick_reason(
                    vi=vi,
                    sku=sku,
                    D=D,
                    node_list=node_list,
                    node_idx=node_idx,
                    lanes_by_from=lanes_by_from,
                    init_by_node=init_agg[sku],
                    supply_by_frc_week=supply_agg[sku],
                    reached=reached,
                    targets_by_node=targets_by_node,
                    total_stock=total_stock,
                    total_demand=total_demand,
                    fairness=t_star,
                    num_participating=len(participating),
                )
                all_reasons.append({"store": st_id, "sku": sku, "code": code})

    # R15: deterministic sorting
    all_shipments.sort(key=lambda r: (r["day"], r["from"], r["to"], r["sku"]))
    all_sales.sort(key=lambda r: (r["store"], r["sku"]))
    all_terminal.sort(key=lambda r: (r["node"], r["sku"]))
    all_reasons.sort(key=lambda r: (r["store"], r["sku"]))

    return {
        "fairness_permille": fairness_permille,
        "shipments": all_shipments,
        "store_sales": all_sales,
        "terminal_stock": all_terminal,
        "cost": {
            "transport_kopecks": total_transport,
            "holding_kopecks": total_holding,
            "total_kopecks": total_transport + total_holding,
        },
        "reasons": all_reasons,
    }
