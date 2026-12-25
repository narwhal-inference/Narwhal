# Agent instructions

## Before you start

- Read [CONTRIBUTING.md](CONTRIBUTING.md) before changing code.
- Read the [documentation style guide](docs/contribute/style-guide.md) before writing documentation, comments, commit messages, issues, or pull requests.
- Search open issues and pull requests for duplicate work. If you find an existing issue or PR covering the same task, stop and tell the user.
- Unless the user is a repository collaborator, check `gh issue view <number> --json state,assignees` before writing code or opening a pull request. If the issue is not open and assigned to the user, stop and tell the user to request assignment on the issue first.
- External contributors may hold one assigned open issue and one open pull request at a time. Stop if the user is not a repository collaborator and already has another assigned open issue or an open pull request.
- If the task requires a [live test](DEVELOPMENT.md#live-tests), confirm that the user has the minimum setup.
- Group small fixes, such as typos, into a single pull request.

Whoever submits the pull request is responsible for reviewing every line, running the tests, and explaining the change.

## Making changes

- Use the [source layout](src/README.md) to find the right package.
- Follow the test, docstring, and comment guidelines in [DEVELOPMENT.md](DEVELOPMENT.md).
- Keep your diff focused on what the task requires.
- When updating a generated file, edit its source and run `make generate`.
- Update the docs whenever a command, setting, route, metric, or journal field changes.
- Never put credentials, network addresses, private paths, or raw run outputs in commits, issues, or pull requests. See [Contributing](CONTRIBUTING.md#pull-requests) for the hardware and model details you can safely share.

## Verifying changes

```bash
make setup
make docs-setup
make test TEST_ARGS='tests/<package>'
```

Replace `<package>` with the package you changed.

- CI runs `make check` when a pull request is marked ready for review and on each push after that. Don't run it yourself, before or after.
- When a command runs in the background, wait for its completion notice. Don't poll its output with `sleep`.

## Opening a pull request

- Open pull requests as drafts using the [pull request template](.github/PULL_REQUEST_TEMPLATE.md), and link the assigned issue.
- List each check and its result under `Checks`, and back up any claims about GPU fleets with a live test.
- Leave the confirmation box unchecked so a human can inspect the diff, check it, and mark the PR ready for review.
- If the issue is missing a `test:` label, add the matching one for your changed paths from the [live tests](DEVELOPMENT.md#live-tests) table.
- Once the PR description lists passing live test results and the tested commit SHA, add `test: GPU results accepted` after your latest push. Never add `test: GPU test waived`.
- If a review asks for more than a small fix, convert the pull request to a draft with `gh pr ready --undo`. Make the changes, run the relevant package tests, and ask the reviewer to mark it ready again.
