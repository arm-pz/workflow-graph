# Workflow Graph

Declarative JSON Schema (`workflow-graph.schema.json`) and shared Python conductor runtime extracted from the three Skillsmith workflow graphs:

- [PR Graph](https://github.com/arm-pz/pr-graph) (`examples/pr-graph.json`)
- [Skill Maintenance Graph](https://github.com/arm-pz/skill-maintenance-graph) (Brew 10 · Descale)
- [Release Gate Graph](https://github.com/arm-pz/release-gate-graph) (Brew 3 · Espresso)

## What is included

| Path | Role |
| --- | --- |
| `schemas/workflow-graph.schema.json` | Generic Draft 2020-12 schema for `graph.json` specs |
| `tools/workflow-graph/conductor.py` | Shared conductor runtime (validates specs/reports, runs sequential/parallel/selective-parallel nodes, enforces round caps, invokes gates) |
| `tools/workflow-graph/expr.py` | Safe AST expression evaluator for edge `when` conditions |
| `tools/workflow-graph/schema_check.py` | Dependency-free JSON Schema validator for graphs and typed node reports |
| `examples/pr-graph.json` | PR Graph expressed in the generic spec |
| `tools/agent-skills/tests/test_workflow_graph.py` | Validates all three graph specs and runs all three topologies on `conductor.py` |

## Validate a graph spec

```sh
python tools/workflow-graph/conductor.py path/to/graph.json --validate-only --graph-root path/to/repo
```

## Run tests

```sh
python -m unittest discover -s tools/agent-skills/tests -v
```
