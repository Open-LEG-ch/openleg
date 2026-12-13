Closes #

<!-- Use Closes only when the issue's acceptance criteria are complete. For partial progress, use Refs # and link the remaining work below. -->

## What changed

<!-- State the user-visible or technical outcome. -->

## Scope and remaining work

- [ ] This PR covers one verifiable outcome, or explains why coupled changes must ship together
- [ ] If this PR has an issue, I checked its acceptance criteria and linked any deferred or incomplete work

<!-- Link parent issues, dependencies, and follow-up issues where relevant. -->

## TDD evidence

- [ ] RED: a focused test failed for the missing or broken behaviour
- [ ] GREEN: the focused test passes
- [ ] Refactor: the smallest useful diff remains
- [ ] `scripts/tdd_cycle.sh gate` passes

## Review and QA

- [ ] I reviewed every changed hunk
- [ ] Maintainer changes: a linked independent AI review (Copilot or
      `codex review`) covers the whole diff at the latest commit
- [ ] Every CodeRabbit finding is fixed or answered with a reason. A
      "Review limit reached" comment is not a review
- [ ] I tested user-facing changes in a real browser on desktop and mobile
- [ ] I checked keyboard focus, reduced motion and horizontal overflow where relevant

## Public repository safety

- [ ] This change contains no secrets, production host details or private operations notes
- [ ] This change contains no citizen data or identifying smart-meter data
- [ ] Documentation and user-facing German use Swiss High German
