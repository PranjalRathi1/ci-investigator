"""AGENT_VERSION is part of the level-1 cache key: bump it whenever a prompt (app/agent/prompts.py)
or an evidence rule (app/rules/evidence.py) changes, so cached reports from older logic are not replayed."""

AGENT_VERSION = "7.3"  # 7.3: reasoning effort and output caps per call role, one empty-summary retry at the lowest effort, the evidence gate gathers every test at once; 7.2: tolerant plain-text parsing, setup diagnosis for environment failures (default-branch fallback), Python-only patches, final-state outcome sentences; 7.1: "In simple terms" in the summary call; 7.0: the action loop (propose, approve, execute, verify by CI, retry/handover); 6.1: only functional changes count (AST without docstrings); 6.0: evidence rules v2
