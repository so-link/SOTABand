"""Static graph analysis. All walks are bounded fixed points, including cyclic graphs."""

from collections import defaultdict, deque
from itertools import combinations

from core.scheme.graph_models import START_PORT, PortRef, TriggerGroup


def _closure(seeds, adjacent):
    seen = set(seeds)
    queue = deque(seen)
    while queue:
        node = queue.popleft()
        for other in adjacent[node]:
            if other not in seen:
                queue.append(other)
                seen.add(other)
    return seen


def _possible(entry, port):
    return not entry.outcomes or any(port in outcome for outcome in entry.outcomes)


def _bound(entry, counts):
    """Maximum simultaneous deliveries in the saturating domain 0, 1, many."""
    if entry.outcomes:
        return min(2, max(sum(counts.get(p, 0) for p in group) for group in entry.outcomes))
    if entry.exit_mode == "single":
        return max(counts.values(), default=0)
    return min(2, sum(counts.values()))


class Topology:
    def __init__(self, start, end, edges, entries, exits, report):
        self.start = start
        self.end = end
        self.edges = edges
        self.entries = entries
        self.exits = exits
        self.report = report
        self.outgoing = defaultdict(list)
        self.incoming = defaultdict(list)
        self.next = defaultdict(set)
        self.prev = defaultdict(set)
        self.inputs = defaultdict(set)
        self.outputs = defaultdict(set)
        for ref in exits:
            self.outputs[ref.node].add(ref)
        for edge in edges.values():
            self.outgoing[edge.from_port].append(edge.edge_id)
            self.incoming[edge.to_port].append(edge.edge_id)
            self.inputs[edge.to_port.node].add(edge.to_port)
            self.next[edge.from_port.node].add(edge.to_port.node)
            self.prev[edge.to_port.node].add(edge.from_port.node)

    def connectivity(self, nodes):
        # Track reachable *entries*, so a disallowed outcome cannot create a fake
        # route to End. A join becomes reachable only after all slots are reachable.
        pending = {g.join_id: set(g.edge_ids) for g in self.groups if g.join_id}
        self.live_inputs = set()
        self.live_outputs = set()
        queue = deque([PortRef(node=self.start, port=START_PORT)])
        while queue:
            ref = queue.popleft()
            if ref in self.live_outputs:
                continue
            self.live_outputs.add(ref)
            for eid in self.outgoing[ref]:
                group = self.by_edge[eid]
                if group.join_id:
                    pending[group.join_id].discard(eid)
                    if pending[group.join_id]:
                        continue
                target = group.target
                if target in self.live_inputs:
                    continue
                self.live_inputs.add(target)
                queue.extend(
                    out
                    for out in self.outputs[target.node]
                    if _possible(self.entries[target], out.port)
                )
        reached = {self.start} | {p.node for p in self.live_inputs}
        for node in nodes:
            if node not in reached:
                self.report(
                    "END_UNREACHABLE" if node == self.end else "UNREACHABLE_NODE",
                    "从开始节点不可达",
                    node=node,
                )
        # Work backwards by port, since two entries of the same node may have
        # entirely different legal outcomes.
        upstream = defaultdict(set)
        for e in self.edges.values():
            for out in self.outputs[e.to_port.node]:
                if _possible(self.entries[e.to_port], out.port):
                    upstream[out].add(e.from_port)
        to_end = _closure(
            [e.from_port for e in self.edges.values() if e.to_port.node == self.end], upstream
        )
        for ref in self.exits:
            if ref not in self.live_outputs:
                continue
            if not self.outgoing[ref]:
                self.report(
                    "UNCONNECTED_EXIT",
                    "出口未连线，支路在此结束。若无并行分支到达结束节点，将缺少最终结果",
                    node=ref.node,
                    port=ref.port,
                    warning=True,
                )
            elif ref not in to_end:
                self.report(
                    "NO_END_PATH",
                    "该出口没有通往结束节点的路径，请确认这是并行旁路",
                    node=ref.node,
                    port=ref.port,
                    warning=True,
                )
        return reached == set(nodes)

    def _dominators(self, nodes):
        dom = {n: set(nodes) for n in nodes}
        dom[self.start] = {self.start}
        changed = True
        while changed:
            changed = False
            for n in nodes:
                if n == self.start:
                    continue
                common = set.intersection(*(dom[p] for p in self.prev[n]))
                if common | {n} != dom[n]:
                    dom[n] = common | {n}
                    changed = True
        return dom

    def _slot(self, eid, anchor, target):
        """Reverse slice cut at F. A path from D straight back into a slot is illegal."""
        outputs, inputs, routes = set(), set(), {eid}
        queue = [self.edges[eid].from_port]
        while queue:
            ref = queue.pop()
            if ref in outputs:
                continue
            if ref.node == target:
                return None
            outputs.add(ref)
            if ref.node == self.start:
                continue
            for entry in self.inputs[ref.node]:
                if entry not in self.live_inputs or not _possible(self.entries[entry], ref.port):
                    continue
                inputs.add(entry)
                if ref.node != anchor:
                    for e in self.incoming[entry]:
                        if self.edges[e].from_port in self.live_outputs:
                            routes.add(e)
                            queue.append(self.edges[e].from_port)
        return frozenset(outputs), frozenset(inputs), frozenset(routes)

    def _region(self, g, dom):
        target = g.target.node

        def error(code, message, eid=None):
            self.report(
                code, f"拼盘 {g.join_id} · {message}", node=target, port=g.target.port, edge=eid
            )

        common = set.intersection(*(dom[self.edges[e].from_port.node] for e in g.edge_ids))
        # Dominators of a reachable node form a chain. The deepest common one
        # is the only possible nearest fork, including direct F -> D slots.
        anchor = max(common, key=lambda n: len(dom[n]))
        # Only the actual AND closes this fork. Reaching another entry of
        # the same target via an independent edge does not close it.
        before_join = defaultdict(set)
        for e in self.edges.values():
            if self.by_edge[e.edge_id].join_id != g.join_id:
                before_join[e.from_port.node].add(e.to_port.node)
        if anchor == target or anchor in _closure(before_join[anchor], before_join):
            error("JOIN_REENTRY", f"未经过汇合就可能重新进入分叉点 {anchor}")
            return None
        owners, producers, entries, routes = {}, {}, {}, {}
        for eid in g.edge_ids:
            if self.edges[eid].from_port not in self.live_outputs:
                error("JOIN_IMPOSSIBLE", "槽位来源出口不可达", eid)
                return None
            slot = self._slot(eid, anchor, target)
            if slot is None:
                error("JOIN_EXTERNAL_ENTRY", "汇合后不能绕过分叉点进入支路", eid)
                return None
            outputs, inputs, routes[eid] = slot
            producers[eid], entries[eid] = outputs, inputs
            branch = {ref.node for ref in outputs} - {anchor}
            if overlap := branch & owners.keys():
                error("JOIN_CROSS_BRANCH", f"支路交叉或存在外部入口 {sorted(overlap)}", eid)
                return None
            owners.update(dict.fromkeys(branch, eid))

        # Even a port that is not currently selected must not provide a back door.
        for n, owner in owners.items():
            if any(p != anchor and owners.get(p) != owner for p in self.prev[n]):
                error("JOIN_EXTERNAL_ENTRY", f"节点 {n} 存在绕过分叉点的入口", owner)
                return None
        if anchor != self.start:
            for entry in self.inputs[anchor] & self.live_inputs:
                spec = self.entries[entry]
                choices = spec.outcomes
                if choices is None:
                    ports = [p.port for p in self.outputs[anchor]]
                    choices = [[p] for p in ports] if spec.exit_mode == "single" else [ports]
                if any(
                    all(
                        any(PortRef(node=anchor, port=p) in refs for p in choice)
                        for refs in producers.values()
                    )
                    for choice in choices
                ):
                    break
            else:
                error("JOIN_IMPOSSIBLE", f"分叉点 {anchor} 没有能同时覆盖所有槽位的出口组合")
                return None
        return g.model_copy(
            update={
                "fork_anchor": anchor,
                "producers": producers,
                "producer_entries": entries,
                "producer_edges": routes,
                "snapshot_owner": owners,
            }
        )

    def _multiplicity(self, g, slot):
        # Backwards least fixed point. A local loop with an exclusive exit is
        # max(loop, 1) = 1. A loop that can also emit on each lap is 1 + loop = 2+.
        counts = defaultdict(int)
        anchor = g.fork_anchor
        watched = g.producer_entries[slot]
        queue = deque(watched)

        def deliveries(ref):
            total = 0
            for eid in self.outgoing[ref]:
                if eid == slot:
                    total += 1
                    continue
                other = self.by_edge[eid]
                if other.target not in watched or other.target.node == anchor:
                    continue
                # A strictly nested AND fires once, even if all its slots arrive.
                # Count the continuation on exactly one representative edge.
                if other.join_id and eid != min(other.edge_ids):
                    continue
                total += counts[other.target]
            return min(2, total)

        while queue:
            entry = queue.popleft()
            value = _bound(
                self.entries[entry], {p.port: deliveries(p) for p in self.outputs[entry.node]}
            )
            if value > counts[entry]:
                counts[entry] = value
                for eid in self.incoming[entry]:
                    parent = self.edges[eid].from_port.node
                    queue.extend(self.inputs[parent] & watched)
        if anchor == self.start:
            return deliveries(PortRef(node=anchor, port=START_PORT))
        return max((counts[e] for e in watched if e.node == anchor), default=0)

    def _index(self, groups):
        self.groups = tuple(groups)
        self.by_edge = {eid: g for g in self.groups for eid in g.edge_ids}

    def analyze(self, nodes, groups):
        self._index(groups)
        if not self.connectivity(nodes):
            return False
        joins = [g for g in groups if g.join_id]
        if not joins:
            return True
        dom = self._dominators(nodes)
        built = {g.join_id: self._region(g, dom) for g in joins}
        if None in built.values():
            return False
        self._index(built.get(g.join_id, g) for g in groups)
        valid = True
        for a, b in combinations(built.values(), 2):
            left = set(a.snapshot_owner) | {a.fork_anchor, a.target.node}
            right = set(b.snapshot_owner) | {b.fork_anchor, b.target.node}
            shared = left & right
            if not shared.intersection(a.snapshot_owner.keys() | b.snapshot_owner.keys()):
                continue
            # Nested regions must be wholly inside a single branch.
            if any(
                inner <= outer.snapshot_owner.keys()
                and len({outer.snapshot_owner[n] for n in inner}) == 1
                for inner, outer in ((left, b), (right, a))
            ):
                continue
            self.report(
                "JOIN_CROSS_REGION",
                f"拼盘 {a.join_id} 与 {b.join_id} 区域交叉",
                node=a.target.node,
                port=a.target.port,
            )
            valid = False
        for group in built.values():
            for eid in group.edge_ids:
                if self._multiplicity(group, eid) > 1:
                    self.report(
                        "JOIN_MULTIPLE_DELIVERIES",
                        f"拼盘 {group.join_id} 的槽位可能在单轮收到 2+ 次投递",
                        node=group.target.node,
                        port=group.target.port,
                        edge=eid,
                    )
                    valid = False
        return valid

    @staticmethod
    def merge(group: TriggerGroup, facts):
        if not group.join_id:
            return facts[group.edge_ids[0]]
        # The owning branch replaces even inherited facts. A sibling's stale
        # pre-fork copy must never restore a port killed during this iteration.
        return frozenset(
            ref
            for eid in group.edge_ids
            for ref in facts[eid]
            if group.snapshot_owner.get(ref.node, eid) == eid
        )

    def must_available(self):
        """Greatest fixed point of definite output facts on individual edges."""
        top = frozenset(self.exits)
        facts = {
            eid: top if e.from_port in self.live_outputs else frozenset()
            for eid, e in self.edges.items()
        }
        paths = defaultdict(list)
        for group in self.groups:
            if all(self.edges[e].from_port in self.live_outputs for e in group.edge_ids):
                paths[group.target].append(group)

        # Worklist rather than one whole-graph sweep per step of a long chain.
        queue = deque(ref for ref in self.exits if ref in self.live_outputs)
        pending = set(queue)
        while queue:
            ref = queue.popleft()
            pending.remove(ref)
            candidates = []
            for entry in self.inputs[ref.node] & self.live_inputs:
                spec = self.entries[entry]
                if not _possible(spec, ref.port):
                    continue
                incoming = frozenset.intersection(*(self.merge(g, facts) for g in paths[entry]))
                # GEN includes all siblings guaranteed *conditional on this exit*.
                generated = {ref.port}
                if spec.outcomes:
                    generated = set.intersection(*(set(o) for o in spec.outcomes if ref.port in o))
                remaining = {p for p in incoming if p.node != ref.node}
                candidates.append(remaining | {PortRef(node=ref.node, port=p) for p in generated})
            new = frozenset(set.intersection(*candidates)) if candidates else frozenset([ref])
            for eid in self.outgoing[ref]:
                if facts[eid] == new:
                    continue
                facts[eid] = new
                target = self.edges[eid].to_port
                for out in self.outputs[target.node] & self.live_outputs:
                    if out not in pending and _possible(self.entries[target], out.port):
                        pending.add(out)
                        queue.append(out)
        return facts
