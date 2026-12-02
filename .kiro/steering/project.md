# Gmail Cleanup: project rules

- Source of truth for behavior is `.kiro/specs/gmail-cleanup/`. Update requirements and design before changing behavior in `cleanup.py`.
- Deletion is permanent. Never change the dry-run default, never add Trash-skipping shortcuts, and never widen the query without an explicit requirement change.
- Never read, print or commit `credentials.json` or `token.json`.
- Python 3, single-file CLI, pinned dependencies in `requirements.txt`.
- Do not run `cleanup.py --execute` from the agent. Dry runs only, and only when the user asks.
