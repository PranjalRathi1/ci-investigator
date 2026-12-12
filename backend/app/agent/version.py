"""AGENT_VERSION is part of the level-1 cache key: bump it whenever a prompt (app/agent/prompts.py)
or an evidence rule (app/rules/evidence.py) changes, so cached reports from older logic are not replayed."""

AGENT_VERSION = "6.1"  # 6.1: only functional changes count (AST without docstrings); 6.0: evidence rules v2
