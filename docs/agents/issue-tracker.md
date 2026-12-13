# Issue tracker: GitHub

Issues and specs for this repository live in GitHub Issues. Use the `gh` CLI for tracker operations and infer the repository from `git remote -v`.

## Conventions

- Create, read, comment on, label, and close issues with `gh issue`.
- Fetch issue comments and labels when evaluating a request.
- Publish specs and tickets as GitHub issues.
- Treat pull requests as implementation surfaces, not incoming requests for triage.
- Use GitHub sub-issues and native issue dependencies for multi-ticket plans when available.
- Follow the [issue and PR scope rules](../engineering-contract.md#issue-and-pr-scope) when splitting work or reporting completion.
- Use `Closes #<number>` only when the PR completes the issue's acceptance criteria. Use `Refs #<number>` for partial progress, and record remaining criteria and linked follow-ups on the issue.

GitHub shares one number space across issues and pull requests. Numbers identify records; they do not indicate priority or execution order. Check both record types and all states when investigating apparent gaps. Resolve an ambiguous reference with `gh pr view <number>` and then `gh issue view <number>`.
