---
name: codegraph-mcp-lite
description: Query the local SQLite code knowledge graph before refactoring, tracing multi-file execution paths, or auditing circular dependencies to avoid wasteful grep loops.
---

# `codegraph-mcp-lite` Agent Skill

Use `codegraph-mcp-lite` whenever you need structural awareness across a Python, TypeScript, JavaScript, or Go codebase without reading dozens of files sequentially.

## Recommended Agent Workflow

1. **Index or refresh the repository (incremental SHA-256, <50ms warm):**
   ```bash
   codegraph-mcp-lite index .
   ```

2. **Check blast radius & ADR constraints BEFORE editing any shared function/class:**
   ```bash
   codegraph-mcp-lite impact "<SymbolOrClass.method>" --root .
   ```
   Review:
   - `Risk Score` (`LOW` / `MEDIUM` / `HIGH` / `CRITICAL`)
   - Direct & transitive callers (including cross-stack TypeScript -> Python HTTP route callers)
   - Covering automated tests (run these after your edit!)
   - Active `ADR-*` architectural guardrails

3. **Trace shortest execution path between two points:**
   ```bash
   codegraph-mcp-lite trace "<EntrySymbol>" --to "<DeepSymbol>" --root .
   ```

4. **Audit coupling hotspots & circular imports:**
   ```bash
   codegraph-mcp-lite hotspots --top 10 --root .
   codegraph-mcp-lite cycles --root .
   ```
