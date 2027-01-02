# Contributing

## Before you start

Search existing discussions, open issues, and pull requests before posting. Use [Discussions](https://github.com/narwhal-inference/Narwhal/discussions) to report bugs, propose features, suggest documentation fixes, or ask questions. Maintainers open an issue once they confirm a report or proposal. For quick help, join the [Discord server](https://discord.gg/FUATWZC4Px).

To take an open issue, comment with your planned approach and wait for a maintainer to assign you. External contributors may hold at most one assigned open issue and one open pull request at a time. Automation closes external pull requests without an assigned open issue or above the one-PR limit.

Changes to local GPU fleets, engine launch, KV transfer, placement, or role switching require a [live test](DEVELOPMENT.md#live-tests). Issues carry a `test:` label for the minimum GPU setup and engine labels for the backends to test. Pick up an issue only when you can run its required tests. If a non-documentation issue doesn't have a `test:` label, add the label for your changed paths or ask a maintainer.

Report security vulnerabilities privately under the [security policy](SECURITY.md).

## Getting set up

Install Git, Make, and Python 3.11 or newer as `python3`. Fork [Narwhal](https://github.com/narwhal-inference/Narwhal), clone your fork, and run:

```bash
make setup
make docs-setup
.venv/bin/pre-commit install
```

Pass `PYTHON=<interpreter>` to `make setup` to use a different Python binary.

## Guides

| Guide | Scope |
| --- | --- |
| [Development](DEVELOPMENT.md) | Checks, tests, generated files, and milestone delivery |
| [Source layout](src/README.md) | Package responsibilities and import boundaries |
| [Documentation style guide](docs/contribute/style-guide.md) | Prose rules for docs, pull requests, and release notes |

## Pull requests

Target `integration` for milestone tasks and `main` for all other changes.

Keep each branch focused on one change and open a draft pull request while working. Run the tests listed on the issue before marking the pull request ready for review. CI runs `make check` once the pull request leaves draft, so skip running `make check` locally. Move the pull request back to draft before pushing larger review updates.

Use a Conventional Commit prefix in the PR title, such as `fix: preserve queued requests`. Allowed types are `feat`, `fix`, `perf`, `docs`, `ci`, `build`, `test`, `refactor`, `chore`, and `revert`.

In the PR description:

- Complete `Change` and `Checks` in the template, plus `Review context` for bug fixes and `Live test results` when live tests apply.
- Check the box confirming that you read and followed this guide and the documentation style guide.
- Keep the description under 400 words, excluding fenced code blocks, and avoid the filler phrases and generic headings in [Checks](docs/contribute/style-guide.md#checks).
- Link your assigned issue with `Closes #<issue>` or `Refs #<issue>`. Repository collaborators must link an issue for any `feat`, `fix`, `perf`, or breaking change.

Add a release note fragment under `changelog.d/` for every user-visible change ([changelog.d/README.md](changelog.d/README.md)). Use `.breaking.md` with `!` in the PR title for breaking changes, and use a `feat:` title when adding `.added.md` fragments.

Strip credentials, network addresses, and private paths from any logs or configs you share. Keep raw run outputs out of commits, issues, and pull requests. You may share GPU hardware details (model, count, and driver) and public model names.

If you use an AI agent, review every line yourself, run the required tests, and be ready to explain the change. Point agents to [AGENTS.md](AGENTS.md).

Maintainers squash-merge pull requests once checks pass. If an assigned pull request doesn't follow this guide, a maintainer moves it back to draft and closes it after 14 days.
