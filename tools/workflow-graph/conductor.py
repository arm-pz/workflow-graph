#!/usr/bin/env python3
"""Shared conductor runtime for Skillsmith workflow graphs.

Loads any graph spec matching `schemas/workflow-graph.schema.json`, validates every node's
output report against its declared JSON Schema, evaluates `when` edge expressions safely,
runs parallel fan-out groups concurrently, enforces `limits.max_rounds`, and hands off to
the deterministic gate.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
WORKFLOW_SCHEMA_PATH = ROOT / "schemas" / "workflow-graph.schema.json"

if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import expr  # noqa: E402
import schema_check  # noqa: E402


class ConductorError(Exception):
    pass


def load_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as err:
        raise ConductorError(f"cannot load JSON from {path}: {err}") from err


def validate_graph_spec(graph: dict, graph_root: Path | None = None, schema_path: Path = WORKFLOW_SCHEMA_PATH) -> list[str]:
    """Validate `graph` against workflow-graph.schema.json plus structural invariants."""
    schema = load_json(schema_path)
    errors = schema_check.validate_against_schema(graph, schema)
    if errors:
        return errors

    nodes = {n["id"]: n for n in graph["nodes"]}
    if len(nodes) != len(graph["nodes"]):
        errors.append("duplicate node id in `nodes`")

    if not any(n["kind"] == "gate" for n in graph["nodes"]):
        errors.append("graph must contain at least one `gate` node")

    for node in graph["nodes"]:
        kind = node["kind"]
        if kind == "gate" and not node.get("script"):
            errors.append(f"gate node `{node['id']}` must declare `script`")
        if kind == "graph" and not node.get("graph"):
            errors.append(f"graph node `{node['id']}` must declare `graph`")
        if graph_root is not None and "output" in node:
            s_path = graph_root / node["output"]["schema"]
            if not s_path.is_file():
                errors.append(f"node `{node['id']}` references missing schema: {node['output']['schema']}")

    valid_sources = set(nodes) | {"start"}
    valid_targets = set(nodes) | {"halt_needs_owner"}
    has_loop = False
    for idx, edge in enumerate(graph["edges"]):
        srcs = edge["from"] if isinstance(edge["from"], list) else [edge["from"]]
        dsts = edge["to"] if isinstance(edge["to"], list) else [edge["to"]]
        for s in srcs:
            if s not in valid_sources:
                errors.append(f"edge {idx}: unknown `from` {s!r}")
        for d in dsts:
            if d not in valid_targets:
                errors.append(f"edge {idx}: unknown `to` {d!r}")
        if edge.get("loop_back"):
            has_loop = True
    if not has_loop:
        errors.append("graph must declare at least one `loop_back: true` edge")

    return errors


def _entry_step(graph: dict) -> tuple[list[str], str, int]:
    """Return (initial_nodes, mode, initial_round)."""
    for edge in graph["edges"]:
        if edge["from"] == "start":
            targets = edge["to"] if isinstance(edge["to"], list) else [edge["to"]]
            return list(targets), edge.get("mode", "sequential"), edge.get("set_round", 1)
    incoming = set()
    for edge in graph["edges"]:
        if edge.get("loop_back"):
            continue
        dsts = edge["to"] if isinstance(edge["to"], list) else [edge["to"]]
        incoming.update(dsts)
    roots = [n["id"] for n in graph["nodes"] if n["id"] not in incoming]
    if not roots:
        raise ConductorError("could not determine entry node(s)")
    return [roots[0]], "sequential", 1


def _outgoing_edges(graph: dict, node_id: str, fan_group: str | None = None) -> list[dict]:
    out = []
    for edge in graph["edges"]:
        srcs = edge["from"] if isinstance(edge["from"], list) else [edge["from"]]
        if node_id in srcs:
            out.append(edge)
        elif fan_group and all(s in srcs for s in fan_group):
            out.append(edge)
    return out


def _default_select_targets(targets: list[str], reports: dict[str, dict]) -> list[str]:
    """Select failing or stale-SHA lane nodes for selective parallel re-runs."""
    fix = reports.get("fix") or {}
    new_sha = fix.get("new_head_sha")
    blocking = {"BLOCK", "INCONCLUSIVE", "HOLD", "fail", "untested", "not-ready", "not-measured"}
    selected = []
    for nid in targets:
        rep = reports.get(nid)
        if rep is None:
            selected.append(nid)
            continue
        if rep.get("verdict") in blocking:
            selected.append(nid)
            continue
        has_open_blocking = any(
            f.get("remediation") in ("open", "fixed-unproven")
            and (f.get("severity") in ("CRITICAL", "HIGH") or f.get("touches") in ("data", "money", "role"))
            for f in rep.get("findings", [])
        )
        if has_open_blocking or (new_sha and rep.get("git_sha") and rep.get("git_sha") != new_sha):
            selected.append(nid)
    return selected or list(targets)


@dataclass
class RunResult:
    status: str  # "passed" | "held" | "needs-owner" | "error"
    rounds: int
    reports: dict[str, dict] = field(default_factory=dict)
    gate_result: dict[str, Any] | None = None
    history: list[dict[str, Any]] = field(default_factory=list)
    reason: str = ""


class BaseRunner:
    """Executor interface for graph nodes."""

    def run_node(self, node: dict, context: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

    def run_gate(self, node: dict, context: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        raise NotImplementedError

    def select_targets(self, edge: dict, targets: list[str], reports: dict[str, dict], context: dict[str, Any]) -> list[str]:
        return _default_select_targets(targets, reports)


class CallbackRunner(BaseRunner):
    """Adapter wrapping Python callables for deterministic tests or in-process scripts."""

    def __init__(
        self,
        node_fn: Callable[[dict, dict[str, Any]], dict[str, Any]],
        gate_fn: Callable[[dict, dict[str, Any]], tuple[int, dict[str, Any]]],
        select_fn: Callable[[dict, list[str], dict[str, dict], dict[str, Any]], list[str]] | None = None,
    ):
        self._node_fn = node_fn
        self._gate_fn = gate_fn
        self._select_fn = select_fn

    def run_node(self, node: dict, context: dict[str, Any]) -> dict[str, Any]:
        return self._node_fn(node, context)

    def run_gate(self, node: dict, context: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return self._gate_fn(node, context)

    def select_targets(self, edge: dict, targets: list[str], reports: dict[str, dict], context: dict[str, Any]) -> list[str]:
        if self._select_fn is not None:
            return self._select_fn(edge, targets, reports, context)
        return super().select_targets(edge, targets, reports, context)


class SubprocessAgentRunner(BaseRunner):
    """Production runner invoking `claude` or `codex` for agent nodes and Python/Node for scripts/gates."""

    def __init__(
        self,
        graph_root: Path,
        target_root: Path,
        run_dir: Path,
        state_path: Path,
        agent: str = "claude",
    ):
        self.graph_root = graph_root
        self.target_root = target_root
        self.run_dir = run_dir
        self.state_path = state_path
        self.agent = agent

    def run_node(self, node: dict, context: dict[str, Any]) -> dict[str, Any]:
        out_path = self.run_dir / node["output"]["file"]
        out_path.parent.mkdir(parents=True, exist_ok=True)
        if node["kind"] == "script" and node.get("script"):
            subprocess.run(
                [sys.executable, str(self.graph_root / node["script"]),
                 "--run-dir", str(self.run_dir), "--state", str(self.state_path)],
                cwd=self.target_root,
                check=False,
            )
            return load_json(out_path)
        prompt = (
            f"Run node `{node['id']}` (round {context['round']}). "
            f"Read agent instructions at {self.graph_root / node['agent']} if present. "
            f"Write valid JSON to {out_path} matching {self.graph_root / node['output']['schema']}."
        )
        if self.agent == "codex":
            subprocess.run(["codex", "exec", "--cd", str(self.target_root), "-"], input=prompt, text=True, check=True)
        else:
            subprocess.run(["claude", "-p", "--output-format", "text", "--add-dir", str(self.graph_root), "--", prompt],
                           cwd=self.target_root, check=True)
        return load_json(out_path)

    def run_gate(self, node: dict, context: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        script = self.graph_root / node["script"]
        proc = subprocess.run(
            [sys.executable, str(script), "--run-dir", str(self.run_dir), "--state", str(self.state_path)],
            cwd=self.target_root,
            capture_output=True,
            text=True,
            check=False,
        )
        try:
            payload = json.loads(proc.stdout) if proc.stdout.strip() else {"raw": proc.stderr}
        except json.JSONDecodeError:
            payload = {"raw": proc.stdout or proc.stderr}
        return proc.returncode, payload


def _validate_node_output(node: dict, report: Any, graph_root: Path | None) -> list[str]:
    if graph_root is None or "output" not in node:
        return [] if isinstance(report, dict) else [f"node `{node['id']}` did not return an object"]
    schema = load_json(graph_root / node["output"]["schema"])
    return schema_check.validate_against_schema(report, schema)


def _run_validated_node(node: dict, runner: BaseRunner, context: dict[str, Any], graph_root: Path | None, run_dir: Path | None) -> dict[str, Any]:
    last_errors: list[str] = []
    for attempt in range(2):
        report = runner.run_node(node, {**context, "attempt": attempt + 1})
        errors = _validate_node_output(node, report, graph_root)
        if not errors:
            if run_dir is not None and "output" in node:
                out_file = run_dir / node["output"]["file"]
                out_file.parent.mkdir(parents=True, exist_ok=True)
                out_file.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
            return report
        last_errors = errors
    raise ConductorError(f"node `{node['id']}` produced invalid report after retry: {'; '.join(last_errors)}")


def run_graph(
    graph: dict,
    runner: BaseRunner,
    graph_root: Path | None = None,
    run_dir: Path | None = None,
    max_steps: int = 50,
    initial_env: dict[str, Any] | None = None,
) -> RunResult:
    """Execute a workflow graph spec deterministically with schema validation and round limits."""
    spec_errors = validate_graph_spec(graph, graph_root=graph_root)
    if spec_errors:
        return RunResult(status="error", rounds=0, reason="; ".join(spec_errors))

    nodes = {n["id"]: n for n in graph["nodes"]}
    max_rounds = graph["limits"]["max_rounds"]
    current_nodes, mode, current_round = _entry_step(graph)
    reports: dict[str, dict] = {}
    history: list[dict[str, Any]] = []
    steps = 0

    while steps < max_steps:
        steps += 1
        ctx = {
            "round": current_round,
            "limits": graph["limits"],
            "reports": dict(reports),
            **(initial_env or {}),
        }

        if len(current_nodes) == 1 and nodes[current_nodes[0]]["kind"] == "gate":
            gate_node = nodes[current_nodes[0]]
            code, payload = runner.run_gate(gate_node, ctx)
            history.append({"step": steps, "round": current_round, "node": gate_node["id"], "kind": "gate", "exit_code": code})
            if code == 0:
                return RunResult(status="passed", rounds=current_round, reports=reports, gate_result=payload, history=history)
            if code == 1:
                return RunResult(status="held", rounds=current_round, reports=reports, gate_result=payload, history=history,
                                 reason="; ".join(payload.get("reasons", [])) or "gate returned exit 1")
            return RunResult(status="error", rounds=current_round, reports=reports, gate_result=payload, history=history,
                             reason=f"gate returned exit {code}")

        # Execute single node or parallel fan-out group.
        ran_nodes: list[str] = []
        if len(current_nodes) > 1 or mode in ("parallel", "selective_parallel"):
            with ThreadPoolExecutor(max_workers=len(current_nodes)) as pool:
                futures = {
                    nid: pool.submit(_run_validated_node, nodes[nid], runner, ctx, graph_root, run_dir)
                    for nid in current_nodes
                }
                for nid, fut in futures.items():
                    try:
                        reports[nid] = fut.result()
                    except ConductorError as err:
                        return RunResult(status="needs-owner", rounds=current_round, reports=reports, history=history, reason=str(err))
                    ran_nodes.append(nid)
                    history.append({"step": steps, "round": current_round, "node": nid, "kind": nodes[nid]["kind"]})
        else:
            nid = current_nodes[0]
            node = nodes[nid]
            if node["kind"] == "graph":
                sub_path = (graph_root / node["graph"]) if graph_root else Path(node["graph"])
                sub_graph = load_json(sub_path)
                sub_res = run_graph(sub_graph, runner, graph_root=sub_path.parent, run_dir=(run_dir / nid if run_dir else None))
                reports[nid] = {"status": sub_res.status, "rounds": sub_res.rounds, "gate_result": sub_res.gate_result}
                if sub_res.status in ("needs-owner", "error"):
                    return RunResult(status=sub_res.status, rounds=current_round, reports=reports, history=history, reason=sub_res.reason)
            else:
                try:
                    reports[nid] = _run_validated_node(node, runner, ctx, graph_root, run_dir)
                except ConductorError as err:
                    return RunResult(status="needs-owner", rounds=current_round, reports=reports, history=history, reason=str(err))
            ran_nodes.append(nid)
            history.append({"step": steps, "round": current_round, "node": nid, "kind": node["kind"]})

        # Evaluate outgoing edges from either the fan-out group or the last executed node.
        eval_env = {"round": current_round, "limits": graph["limits"], **reports, **(initial_env or {})}
        fan_group = nodes[ran_nodes[0]].get("fan_out_group")
        group_nodes = [n["id"] for n in graph["nodes"] if fan_group and n.get("fan_out_group") == fan_group]
        candidate_edges = []
        if fan_group:
            for edge in graph["edges"]:
                srcs = edge["from"] if isinstance(edge["from"], list) else [edge["from"]]
                if set(srcs) == set(group_nodes):
                    candidate_edges.append(edge)
        if not candidate_edges:
            candidate_edges = _outgoing_edges(graph, ran_nodes[-1])

        matched = None
        for edge in candidate_edges:
            if expr.eval_when(edge.get("when"), eval_env):
                matched = edge
                break
        if matched is None:
            return RunResult(status="error", rounds=current_round, reports=reports, history=history,
                             reason=f"no outgoing edge matched from {ran_nodes} at round {current_round}")

        targets = matched["to"] if isinstance(matched["to"], list) else [matched["to"]]
        if targets == ["halt_needs_owner"]:
            return RunResult(status="needs-owner", rounds=current_round, reports=reports, history=history,
                             reason=f"halted at round {current_round} via edge from {ran_nodes}")

        if matched.get("set_round") is not None:
            current_round = matched["set_round"]
        if matched.get("increment_round"):
            current_round += matched["increment_round"]
        if current_round > max_rounds:
            return RunResult(status="needs-owner", rounds=current_round, reports=reports, history=history,
                             reason=f"round cap exceeded ({current_round} > {max_rounds})")

        next_mode = matched.get("mode", "sequential")
        if next_mode == "selective_parallel":
            targets = runner.select_targets(matched, list(targets), reports, ctx)
        current_nodes = list(targets)
        mode = next_mode

    return RunResult(status="error", rounds=current_round, reports=reports, history=history,
                     reason=f"max_steps ({max_steps}) exceeded")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Validate or run a Skillsmith workflow graph.")
    parser.add_argument("graph", type=Path, help="Path to graph.json")
    parser.add_argument("--validate-only", action="store_true", help="Validate graph.json against workflow-graph.schema.json and exit")
    parser.add_argument("--graph-root", type=Path, help="Base directory for resolving schema/agent/gate paths")
    parser.add_argument("--target-root", type=Path, default=Path("."), help="Target repository checkout")
    parser.add_argument("--run-dir", type=Path, help="Directory for node JSON outputs")
    parser.add_argument("--state", type=Path, help="Live-state JSON passed to gate and scripts")
    parser.add_argument("--agent", choices=("claude", "codex"), default="claude")
    args = parser.parse_args(argv)

    graph = load_json(args.graph)
    errors = validate_graph_spec(graph, graph_root=args.graph_root)
    if errors:
        print(json.dumps({"valid": False, "errors": errors}, indent=2))
        return 1
    if args.validate_only:
        print(json.dumps({"valid": True, "id": graph["id"], "nodes": len(graph["nodes"]), "edges": len(graph["edges"])}, indent=2))
        return 0
    if not args.run_dir or not args.state:
        parser.error("--run-dir and --state are required unless --validate-only is set")
    graph_root = args.graph_root or (args.graph.resolve().parents[2] if len(args.graph.resolve().parents) >= 3 else args.graph.resolve().parent)
    runner = SubprocessAgentRunner(graph_root, args.target_root, args.run_dir, args.state, agent=args.agent)
    res = run_graph(graph, runner, graph_root=graph_root, run_dir=args.run_dir)
    print(json.dumps({"status": res.status, "rounds": res.rounds, "reason": res.reason, "gate_result": res.gate_result}, indent=2))
    return 0 if res.status == "passed" else (1 if res.status in ("held", "needs-owner") else 2)


if __name__ == "__main__":
    sys.exit(main())
