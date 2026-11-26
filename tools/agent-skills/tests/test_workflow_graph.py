"""Tests for workflow-graph.schema.json, expr.py, schema_check.py, and conductor.py."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "tools" / "workflow-graph"))
import conductor
import expr
import schema_check

RELEASE_GRAPH_ROOT = ROOT.parent / "release-gate-graph"


class WorkflowGraphTest(unittest.TestCase):
    def test_pr_graph_validates_against_workflow_schema(self):
        graph = conductor.load_json(ROOT / "examples" / "pr-graph.json")
        self.assertEqual(conductor.validate_graph_spec(graph), [])

    def test_release_gate_graph_validates_against_workflow_schema(self):
        graph_path = RELEASE_GRAPH_ROOT / "tools" / "release-gate-graph" / "graph.json"
        if not graph_path.is_file():
            self.skipTest("sibling release-gate-graph checkout not present")
        graph = conductor.load_json(graph_path)
        self.assertEqual(conductor.validate_graph_spec(graph, graph_root=RELEASE_GRAPH_ROOT), [])

    def test_descale_graph_validates_against_workflow_schema(self):
        # Matches arm-pz/skill-maintenance-graph tools/descale-graph/graph.json.
        descale = {
            "$schema": "https://skillsmith.tech/schemas/workflow-graph.schema.json",
            "id": "descale",
            "brew": 10,
            "name": "Descale",
            "title": "Maintain the skill family",
            "version": "0.1.0",
            "description": "Typed, loop-backed, code-gated workflow.",
            "trigger": {"sources": [{"type": "manual", "command": "run descale-graph"}]},
            "limits": {"max_rounds": 3, "on_round_cap": "needs-owner"},
            "labels": {"hold": "hold", "hands-off": "skip", "needs-owner": "stop"},
            "protected_paths": [".github/workflows/"],
            "nodes": [
                {"id": "triage", "kind": "script", "output": {"file": "triage.json", "schema": "s.json"}},
                {"id": "tune", "kind": "agent", "output": {"file": "tune.json", "schema": "s.json"}},
                {"id": "verify", "kind": "hybrid", "fresh_eyes": True, "output": {"file": "verify.json", "schema": "s.json"}},
                {"id": "release", "kind": "agent", "optional": True, "output": {"file": "rel.json", "schema": "s.json"}},
                {"id": "upstream", "kind": "script", "output": {"file": "up.json", "schema": "s.json"}},
                {"id": "gate", "kind": "gate", "script": "tools/descale-graph/descale_gate.py"},
            ],
            "edges": [
                {"from": "triage", "to": "gate", "when": "triage.verdict == 'clean'"},
                {"from": "triage", "to": "tune", "when": "triage.verdict == 'regressions_found'", "set_round": 1},
                {"from": "tune", "to": "halt_needs_owner", "when": "any(r.status == 'escalate' for r in tune.results)"},
                {"from": "tune", "to": "verify", "when": "all(r.status != 'escalate' for r in tune.results)"},
                {"from": "verify", "to": "tune", "when": "verify.verdict == 'fail' and round < limits.max_rounds", "increment_round": 1, "loop_back": True},
                {"from": "verify", "to": "halt_needs_owner", "when": "verify.verdict == 'fail' and round >= limits.max_rounds"},
                {"from": "verify", "to": "release", "when": "verify.verdict == 'pass' and any(r.behavior_changed for r in tune.results)"},
                {"from": "verify", "to": "upstream", "when": "verify.verdict == 'pass' and not any(r.behavior_changed for r in tune.results)"},
                {"from": "release", "to": "halt_needs_owner", "when": "release.verdict == 'fail'"},
                {"from": "release", "to": "upstream", "when": "release.verdict == 'pass'"},
                {"from": "upstream", "to": "gate", "when": "always"},
            ],
        }
        self.assertEqual(conductor.validate_graph_spec(descale), [])

    def test_expr_safety_and_semantics(self):
        env = {
            "round": 2,
            "limits": {"max_rounds": 3},
            "fix": {"results": [{"status": "fixed"}, {"status": "wont_fix"}]},
            "triage_lanes": {"posture": "HOLD"},
        }
        self.assertTrue(expr.eval_when("triage_lanes.posture == 'HOLD' and round < limits.max_rounds", env))
        self.assertFalse(expr.eval_when("any(r.status == 'escalate' for r in fix.results)", env))
        self.assertTrue(expr.eval_when("all(r.status != 'escalate' for r in fix.results)", env))
        for bad in ("__import__('os').system('echo x')", "fix.__class__", "open('x')"):
            with self.assertRaises(expr.ExprError):
                expr.eval_when(bad, env)

    def test_conductor_runs_pr_graph_loop_and_caps_at_three(self):
        graph = conductor.load_json(ROOT / "examples" / "pr-graph.json")
        calls = []

        def run_node(node, ctx):
            calls.append((node["id"], ctx["round"]))
            if node["id"] == "review":
                if ctx["round"] == 1:
                    return {"verdict": "fail", "findings": [{"severity": "HIGH"}]}
                return {"verdict": "pass", "findings": [{"severity": "LOW"}]}
            return {"results": [{"status": "fixed"}]}

        runner = conductor.CallbackRunner(run_node, lambda n, c: (0, {"pass": True}))
        res = conductor.run_graph(graph, runner)
        self.assertEqual(res.status, "passed")
        self.assertEqual(res.rounds, 2)
        self.assertEqual(calls, [("review", 1), ("fix", 1), ("review", 2)])

        # Always failing review hits round 3 cap -> needs-owner.
        always_fail = conductor.CallbackRunner(
            lambda n, c: {"verdict": "fail", "findings": [{"severity": "HIGH"}]} if n["id"] == "review" else {"results": [{"status": "fixed"}]},
            lambda n, c: (0, {"pass": True}),
        )
        capped = conductor.run_graph(graph, always_fail)
        self.assertEqual(capped.status, "needs-owner")
        self.assertEqual(capped.rounds, 3)

    def test_conductor_runs_release_gate_parallel_and_selective_loop(self):
        graph_path = RELEASE_GRAPH_ROOT / "tools" / "release-gate-graph" / "graph.json"
        if not graph_path.is_file():
            self.skipTest("sibling release-gate-graph checkout not present")
        graph = conductor.load_json(graph_path)
        ran = []
        sha1, sha2 = "a" * 40, "b" * 40

        def make_lane(lane_name, round_num, verdict, sha, findings):
            return {
                "run_id": "20261126-1915",
                "round": round_num,
                "lane": lane_name,
                "repository": "arm-pz/demo",
                "branch": "release-gate-graph/20261126-1915",
                "target": "http://127.0.0.1:3100",
                "git_sha": sha,
                "recorded_at": "2026-11-26",
                "verdict": verdict,
                "checker_exit": 0 if lane_name == "app-tests" else None,
                "descoped_by": None,
                "notes": None,
                "findings": findings,
            }

        def run_node(node, ctx):
            nid, rnd = node["id"], ctx["round"]
            ran.append((nid, rnd))
            if nid == "exposure":
                return make_lane("exposure", rnd, "PASS", sha1 if rnd == 1 else sha2, [])
            if nid == "app_tests":
                if rnd == 1:
                    return make_lane("app-tests", 1, "HOLD", sha1, [{
                        "id": "REDTEAM-S02", "route": "/api/invoices/201", "severity": "HIGH",
                        "remediation": "open", "evidence": "status=200", "touches": "data", "accepted_by": None,
                    }])
                return make_lane("app-tests", 2, "ready", sha2, [{
                    "id": "REDTEAM-S02", "route": "/api/invoices/201", "severity": "HIGH",
                    "remediation": "fixed-verified", "evidence": "status=404", "touches": "data", "accepted_by": None,
                }])
            if nid == "perf":
                return make_lane("perf", rnd, "measured", sha1 if rnd == 1 else sha2, [])
            if nid == "triage_lanes":
                posture = "HOLD" if ctx["reports"]["app_tests"]["verdict"] == "HOLD" else "ready"
                return {
                    "pass": posture == "ready",
                    "posture": posture,
                    "rules": [] if posture == "ready" else [{"code": "R1", "text": "app-tests HOLD"}],
                    "reasons": [] if posture == "ready" else ["app-tests HOLD"],
                    "gaps": [], "accepted": [], "coverage": "exposure=PASS app-tests=HOLD perf=measured", "summary": {},
                }
            if nid == "fix":
                return {
                    "run_id": "20261126-1915",
                    "round": rnd,
                    "repository": "arm-pz/demo",
                    "branch": "release-gate-graph/20261126-1915",
                    "base_sha": sha1,
                    "new_head_sha": sha2,
                    "results": [{
                        "id": "REDTEAM-S02", "lane": "app-tests", "status": "fixed",
                        "files_changed": ["server.js"], "commit": "1234567",
                        "negative_control": "passed", "note": "Added ownership check",
                    }],
                }
            raise AssertionError(f"unexpected node {nid}")

        with tempfile.TemporaryDirectory() as tmp:
            runner = conductor.CallbackRunner(run_node, lambda n, c: (0, {"pass": True, "posture": "ready"}))
            res = conductor.run_graph(graph, runner, graph_root=RELEASE_GRAPH_ROOT, run_dir=Path(tmp))

        self.assertEqual(res.status, "passed", res.reason)
        self.assertEqual(res.rounds, 2)
        # Round 1 ran all 3 lanes; fix moved head_sha so round 2 re-ran all 3 stale/failing lanes.
        self.assertIn(("exposure", 1), ran)
        self.assertIn(("app_tests", 1), ran)
        self.assertIn(("perf", 1), ran)
        self.assertIn(("app_tests", 2), ran)

    def test_subgraph_composition_node(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "sub.json").write_text(json.dumps({
                "id": "sub", "name": "Sub", "title": "Sub", "version": "0.1.0", "description": "Sub",
                "trigger": {"sources": [{"type": "manual"}]},
                "limits": {"max_rounds": 2, "on_round_cap": "needs-owner"},
                "labels": {"hold": "h", "hands-off": "x", "needs-owner": "n"},
                "protected_paths": [],
                "nodes": [
                    {"id": "step", "kind": "script"},
                    {"id": "gate", "kind": "gate", "script": "g.py"},
                ],
                "edges": [
                    {"from": "step", "to": "gate", "when": "step.ok == True"},
                    {"from": "step", "to": "step", "when": "step.ok == False", "increment_round": 1, "loop_back": True},
                ],
            }), encoding="utf-8")
            parent = {
                "id": "parent", "name": "Parent", "title": "Parent", "version": "0.1.0", "description": "Parent",
                "trigger": {"sources": [{"type": "manual"}]},
                "limits": {"max_rounds": 2, "on_round_cap": "needs-owner"},
                "labels": {"hold": "h", "hands-off": "x", "needs-owner": "n"},
                "protected_paths": [],
                "nodes": [
                    {"id": "sub_call", "kind": "graph", "graph": "sub.json"},
                    {"id": "gate", "kind": "gate", "script": "g.py"},
                ],
                "edges": [
                    {"from": "sub_call", "to": "gate", "when": "sub_call.status == 'passed'"},
                    {"from": "sub_call", "to": "sub_call", "when": "sub_call.status != 'passed'", "increment_round": 1, "loop_back": True},
                ],
            }
            runner = conductor.CallbackRunner(lambda n, c: {"ok": True}, lambda n, c: (0, {"pass": True}))
            res = conductor.run_graph(parent, runner, graph_root=root)
            self.assertEqual(res.status, "passed")


if __name__ == "__main__":
    unittest.main()
