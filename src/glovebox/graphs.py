"""Program asset lineage and run-scoped intent/evidence projections."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class AssetNode:
    asset_id: str
    kind: str = "asset"
    namespace: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


class AssetGraph:
    def __init__(self):
        self.assets = {}
        self.edges = {}
        self.reverse = {}

    def add_asset(
        self, asset: AssetNode | str, kind: str = "asset", namespace: str = "", metadata=None
    ):
        node = (
            asset
            if isinstance(asset, AssetNode)
            else AssetNode(asset, kind, namespace, metadata or {})
        )
        self.assets[node.asset_id] = node
        return node

    def add_edge(self, upstream_id: str, downstream_id: str):
        self.edges.setdefault(upstream_id, set()).add(downstream_id)
        self.reverse.setdefault(downstream_id, set()).add(upstream_id)

    def _walk(self, start, graph, depth):
        seen = set()
        frontier = {start}
        for _ in range(max(0, depth)):
            frontier = {n for item in frontier for n in graph.get(item, set()) if n not in seen}
            seen |= frontier
        return [self.assets[n] for n in sorted(seen) if n in self.assets]

    def upstream(self, asset_id, depth=1):
        return self._walk(asset_id, self.reverse, depth)

    def downstream(self, asset_id, depth=1):
        return self._walk(asset_id, self.edges, depth)


@dataclass
class IntentNode:
    intent_id: str
    goal_id: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class FactNode:
    fact_id: str
    intent_id: str
    content: Any
    asset_id: str | None = None
    receipt_id: str | None = None


class IntentGraph:
    def __init__(self):
        self.goals = {}
        self.intents = {}
        self.facts = {}
        self.receipts = {}
        self.receipt_status = {}

    def record_goal(self, goal_id, content=None):
        self.goals[goal_id] = content
        return goal_id

    def record_intent(self, intent_id, goal_id=None, metadata=None):
        node = IntentNode(intent_id, goal_id, metadata or {})
        self.intents[intent_id] = node
        return node

    def record_fact(self, fact_id, intent_id, content, asset_id=None):
        node = FactNode(fact_id, intent_id, content, asset_id)
        self.facts[fact_id] = node
        return node

    def anchor_receipt(self, fact_id, receipt_id, status="passed"):
        self.receipts.setdefault(fact_id, []).append(receipt_id)
        self.receipt_status[receipt_id] = status
        self.facts[fact_id].receipt_id = receipt_id


class CoverageLedger:
    def __init__(self, asset_graph, intent_graph):
        self.asset_graph = asset_graph
        self.intent_graph = intent_graph

    def compute(self, modified_asset_ids):
        impacted = set(modified_asset_ids)
        for asset_id in list(impacted):
            impacted.update(x.asset_id for x in self.asset_graph.downstream(asset_id, depth=9999))
        passing = {
            f.asset_id
            for f in self.intent_graph.facts.values()
            if f.asset_id
            and f.receipt_id
            and self.intent_graph.receipt_status.get(f.receipt_id) == "passed"
        }
        return {
            "impacted_assets": impacted,
            "covered_assets": impacted & passing,
            "uncovered_assets": impacted - passing,
        }


@dataclass
class WorkerIntentProjection:
    intent_id: str
    target_assets: list[str]
    upstream_assets: list[str]
    downstream_assets: list[str]
    facts: list[FactNode]
    omitted_facts: int
    snapshots: list[Any]
    omitted_snapshots: int


def build_worker_projection(
    asset_graph, intent_graph, intent_id, target_assets, config, snapshots=None
):
    up = set()
    down = set()
    for aid in target_assets:
        up.update(n.asset_id for n in asset_graph.upstream(aid, config.lineage_depth))
        down.update(n.asset_id for n in asset_graph.downstream(aid, config.lineage_depth))
    relevant = [
        f
        for f in intent_graph.facts.values()
        if f.intent_id == intent_id
        and (f.asset_id is None or f.asset_id in up | down | set(target_assets))
    ]
    snaps = list(snapshots or [])
    return WorkerIntentProjection(
        intent_id,
        list(target_assets),
        sorted(up),
        sorted(down),
        relevant[: config.max_facts],
        max(0, len(relevant) - config.max_facts),
        snaps[: config.max_snapshots],
        max(0, len(snaps) - config.max_snapshots),
    )
