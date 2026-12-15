"""Session-local aliases at the model boundary; persisted facts keep full identifiers.

Only citable references cross the boundary. When the session holds a reading's
``allowed_refs``, a ``ref_id`` outside that set (a knowledge-base entry, another reading's
fact) is removed from the model's view instead of being numbered, so every R-number the model
sees is one it may submit. Full results, with every source, stay in state and the trace.
"""

from copy import deepcopy
from dataclasses import dataclass, field


@dataclass
class MemoryRefs:
    """Turn-local labels, independent of calculation aliases and the tool cache."""

    items: dict[str, dict] = field(default_factory=dict)
    viewed: dict[str, dict] = field(default_factory=dict)

    def register(self, item: dict) -> str:
        for alias, old in self.items.items():
            if (item["kind"], item["item_id"]) == (old["kind"], old["item_id"]):
                return alias
        alias = f"M{len(self.items) + 1}"
        self.items[alias] = item
        return alias

    def resolve(self, refs):
        """Only call after checking inline claims against the individual snapshots."""
        stable, used = [], []
        for ref in dict.fromkeys(refs):
            alias, _, fact = ref.partition(".")
            source = self.items[alias]
            used.append(source)
            if fact:
                # A response locates its parent's calculation, never its own.
                rid = self.viewed[alias]["reading_id"]
                used.append({"kind": "reading", "item_id": rid})
                entry = {"kind": "reading", "record_id": rid, "fact_id": fact}
            else:
                entry = {"kind": source["kind"], "record_id": source["item_id"]}
                if source["kind"] == "response":
                    entry["reading_id"] = source["parent_id"]
            if entry not in stable:
                stable.append(entry)
        return stable, used


def short(ref: str, session) -> str:
    """The R-number the model knows this reference by; numbered on first use."""
    aliases = session.state.setdefault("ref_alias", {})
    for alias, full in aliases.items():
        if full == ref:
            return alias
    alias = f"R{len(aliases) + 1}"
    aliases[alias] = ref
    return alias


def transform(value, session, *, restore=False):
    aliases = session.state.get("ref_alias", {})
    reverse = {full: alias for alias, full in aliases.items()}
    citable = None if restore else session.state.get("allowed_refs")
    hidden = object()

    def ref(item):
        if not isinstance(item, str):
            return item
        if restore:
            return aliases.get(item, item)
        if citable is not None and item not in citable:
            return hidden
        if item not in reverse:
            session.state.setdefault("ref_alias", aliases)
            alias = f"R{len(aliases) + 1}"
            aliases[alias] = item
            reverse[item] = alias
        return reverse[item]

    def walk(item, key=None):
        if key == "ref_id":
            return ref(item)
        if key == "ref_ids" and isinstance(item, list):
            return [r for r in (ref(v) for v in item) if r is not hidden]
        if isinstance(item, dict):
            walked = {k: walk(v, k) for k, v in item.items()}
            return {k: v for k, v in walked.items() if v is not hidden}
        if isinstance(item, list):
            return [walk(v) for v in item]
        return item

    return walk(value)


def constrain(schema: dict, session) -> dict:
    """List the R-numbers the model has seen and may cite in its ``ref_id``/``ref_ids`` fields.

    The enum guides generation only; Guard and the output validators still decide.
    """
    allowed = session.state.get("allowed_refs")
    aliases = session.state.get("ref_alias", {})
    citable = sorted(
        (alias for alias, full in aliases.items() if allowed and full in allowed),
        key=lambda alias: int(alias[1:]),
    )
    if not citable:
        return schema
    schema = deepcopy(schema)

    def walk(node):
        if isinstance(node, list):
            for value in node:
                walk(value)
            return
        if not isinstance(node, dict):
            return
        properties = node.get("properties") or {}
        single = properties.get("ref_id")
        if isinstance(single, dict) and single.get("type") == "string":
            single["enum"] = citable
        ref_ids_prop = properties.get("ref_ids") or {}
        items = ref_ids_prop.get("items")
        if isinstance(items, dict) and items.get("type") == "string":
            items["enum"] = citable
        for variant in ref_ids_prop.get("anyOf") or ():
            var_items = variant.get("items") if isinstance(variant, dict) else None
            if isinstance(var_items, dict) and var_items.get("type") == "string":
                var_items["enum"] = citable
        for value in node.values():
            walk(value)

    walk(schema)
    return schema
