"""Local YAML target lists; private portfolio projections implement TargetSource."""

from pathlib import Path

import yaml

from .ports import Target


class YamlTargets:
    def __init__(self, path: Path):
        self.path = path

    def load(self) -> list[Target]:
        data = yaml.safe_load(self.path.read_text(encoding="utf-8"))
        if (
            not isinstance(data, dict)
            or set(data) != {"targets"}
            or not isinstance(data["targets"], list)
        ):
            raise ValueError("expected a targets list")
        targets = []
        for item in data["targets"]:
            if not isinstance(item, dict) or set(item) - {"issuer", "queries", "wiki_slug"}:
                raise ValueError("invalid target")
            queries = item.get("queries")
            if (
                not isinstance(item.get("issuer"), str)
                or not isinstance(queries, list)
                or any(not isinstance(q, str) for q in queries)
                or (item.get("wiki_slug") is not None and not isinstance(item["wiki_slug"], str))
            ):
                raise ValueError("invalid target fields")
            targets.append(Target(item["issuer"], tuple(queries), item.get("wiki_slug")))
        if len({t.issuer for t in targets}) != len(targets):
            raise ValueError("duplicate issuer")
        return targets
