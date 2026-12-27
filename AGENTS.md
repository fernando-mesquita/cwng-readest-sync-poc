# Project instructions

This is an independent, public proof of concept (PoC) based on CWNG–Readest Sync 0.4.4, intended for technical review and upstream collaboration. There is no commitment to ongoing maintenance, support, updates or future compatibility. Keep it separate from any private installation, repository or deployment. No automatic upstream/private sync or production access.

- Preserve runtime behavior, CLI, read-only library access, identity checks, backup and deletion safeguards. Do not modify runtime without explicit approval.
- Use synthetic tests, mocked APIs and disposable local directories. Never use personal books, account details, operational data, credentials, private commit history or production hosts. Preserve upstream copyright and AGPL-3.0 license.
- Run `python3 -m unittest discover -s tests -v` before submitting changes. Distinguish offline checks from real integration tests.
- Maintain the project owner as commit author; add `Assisted-by: Borges (ChatGPT)` and/or `Assisted-by: Codex (OpenAI)` in commit messages as applicable. Preserve the README signature.
- Keep the repository small and review-oriented; prefer standard library and avoid new dependencies or workflows without approval.
