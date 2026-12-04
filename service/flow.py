"""Fast flat-array Dinic max-flow and Dijkstra-with-potentials min-cost flow."""

from collections import deque
import heapq

INF = 10**15
INF_COST = 1 << 100


class Dinic:
    """Maximum flow using Dinic's algorithm with flat forward-star arrays."""

    __slots__ = ("n", "head", "to", "cap", "nxt", "level", "it")

    def __init__(self, n: int):
        self.n = n
        self.head = [-1] * n
        self.to: list[int] = []
        self.cap: list[int] = []
        self.nxt: list[int] = []
        self.level = [0] * n
        self.it = [0] * n

    def add_edge(self, u: int, v: int, c: int) -> int:
        idx = len(self.to)
        self.to.append(v)
        self.cap.append(c)
        self.nxt.append(self.head[u])
        self.head[u] = idx

        self.to.append(u)
        self.cap.append(0)
        self.nxt.append(self.head[v])
        self.head[v] = idx + 1
        return idx

    def _bfs(self, s: int, t: int) -> bool:
        level = [-1] * self.n
        level[s] = 0
        q = deque((s,))
        head = self.head
        to = self.to
        cap = self.cap
        nxt = self.nxt
        while q:
            u = q.popleft()
            lu = level[u] + 1
            e = head[u]
            while e != -1:
                if cap[e] > 0:
                    v = to[e]
                    if level[v] == -1:
                        level[v] = lu
                        if v == t:
                            self.level = level
                            return True
                        q.append(v)
                e = nxt[e]
        self.level = level
        return level[t] != -1

    def _dfs(self, u: int, t: int, pushed: int) -> int:
        if pushed == 0 or u == t:
            return pushed
        level = self.level
        lu = level[u] + 1
        to = self.to
        cap = self.cap
        nxt = self.nxt
        it = self.it
        e = it[u]
        while e != -1:
            it[u] = e
            if cap[e] > 0:
                v = to[e]
                if level[v] == lu:
                    tr = self._dfs(v, t, pushed if pushed < cap[e] else cap[e])
                    if tr > 0:
                        cap[e] -= tr
                        cap[e ^ 1] += tr
                        return tr
            e = nxt[e]
        level[u] = -1
        return 0

    def max_flow(self, s: int, t: int) -> int:
        flow = 0
        head = self.head
        while self._bfs(s, t):
            self.it = head[:]
            while True:
                pushed = self._dfs(s, t, INF)
                if pushed == 0:
                    break
                flow += pushed
        return flow


class MinCostFlow:
    """Min-cost max-flow using Dijkstra with Johnson potentials (non-negative initial costs)."""

    __slots__ = ("n", "head", "to", "cap", "cost", "nxt")

    def __init__(self, n: int):
        self.n = n
        self.head = [-1] * n
        self.to: list[int] = []
        self.cap: list[int] = []
        self.cost: list[int] = []
        self.nxt: list[int] = []

    def add_edge(self, u: int, v: int, c: int, w: int) -> int:
        idx = len(self.to)
        self.to.append(v)
        self.cap.append(c)
        self.cost.append(w)
        self.nxt.append(self.head[u])
        self.head[u] = idx

        self.to.append(u)
        self.cap.append(0)
        self.cost.append(-w)
        self.nxt.append(self.head[v])
        self.head[v] = idx + 1
        return idx

    def min_cost_flow(self, s: int, t: int, max_f: int = INF) -> tuple[int, int]:
        n = self.n
        head = self.head
        to = self.to
        cap = self.cap
        cost = self.cost
        nxt = self.nxt

        pi = [0] * n
        flow = 0
        total_cost = 0
        heappush = heapq.heappush
        heappop = heapq.heappop

        while flow < max_f:
            dist = [INF_COST] * n
            dist[s] = 0
            pq = [(0, s)]
            while pq:
                d, u = heappop(pq)
                if d > dist[u]:
                    continue
                pu = pi[u]
                e = head[u]
                while e != -1:
                    if cap[e] > 0:
                        v = to[e]
                        nd = d + cost[e] + pu - pi[v]
                        if nd < dist[v]:
                            dist[v] = nd
                            heappush(pq, (nd, v))
                    e = nxt[e]
            if dist[t] == INF_COST:
                break
            for v in range(n):
                if dist[v] < INF_COST:
                    pi[v] += dist[v]

            # Push blocking flow along tight (zero reduced cost) DAG using Dinic BFS + DFS
            tight_cost = pi[t]
            while flow < max_f:
                level = [-1] * n
                level[s] = 0
                q = deque((s,))
                while q:
                    u = q.popleft()
                    lu = level[u] + 1
                    pu = pi[u]
                    e = head[u]
                    while e != -1:
                        if cap[e] > 0:
                            v = to[e]
                            if level[v] == -1 and cost[e] + pu - pi[v] == 0:
                                level[v] = lu
                                if v == t:
                                    break
                                q.append(v)
                        e = nxt[e]
                if level[t] == -1:
                    break

                it = head[:]

                def dfs(u: int, pushed: int) -> int:
                    if pushed == 0 or u == t:
                        return pushed
                    lu = level[u] + 1
                    pu = pi[u]
                    e = it[u]
                    while e != -1:
                        it[u] = e
                        if cap[e] > 0:
                            v = to[e]
                            if level[v] == lu and cost[e] + pu - pi[v] == 0:
                                tr = dfs(v, pushed if pushed < cap[e] else cap[e])
                                if tr > 0:
                                    cap[e] -= tr
                                    cap[e ^ 1] += tr
                                    return tr
                        e = nxt[e]
                    return 0

                pushed_any = False
                while flow < max_f:
                    tr = dfs(s, max_f - flow)
                    if tr == 0:
                        break
                    flow += tr
                    total_cost += tr * tight_cost
                    pushed_any = True
                if not pushed_any:
                    break

        return flow, total_cost
