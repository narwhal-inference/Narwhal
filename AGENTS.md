# Agent instructions

## Before you start

- Read [CONTRIBUTING.md](CONTRIBUTING.md) and the [documentation style guide](docs/contribute/style-guide.md) before changing code or prose.
- Search open issues and pull requests first. If one already covers the task, stop and tell the user.
- Unless the user is a repository collaborator, run `gh issue view <number> --json state,assignees` before writing code or opening a pull request. Stop and ask the user to request assignment if the issue isn't open and assigned to them. Also stop if they already hold another assigned open issue or open pull request.
- If the task requires a [live test](DEVELOPMENT.md#live-tests), check that the user has the required setup.
- Group small fixes, such as typos, into one pull request.

## Making changes

- Use the [source layout](src/README.md) to locate the right package, and follow the coding and test rules in [DEVELOPMENT.md](DEVELOPMENT.md).
- Write documentation and docstrings in Simplified Technical English.
- Keep the diff focused on the task.
- Edit the generator source behind any generated file, then run `make generate`.
- Update documentation whenever a command, setting, route, metric, or journal field changes.
- Keep credentials, network addresses, private paths, and raw run outputs out of commits, issues, and pull requests. See [Pull requests](CONTRIBUTING.md#pull-requests) for hardware and model details you can share.

## Verifying changes

```bash
make setup
make docs-setup
make test TEST_ARGS='tests/<package>'
```

Replace `<package>` with the package you changed.

- Do not run `make check` locally. CI runs it once a pull request leaves draft.
- Wait for background commands to finish instead of polling with `sleep`.

## Opening a pull request

- Open a draft pull request using the [pull request template](.github/PULL_REQUEST_TEMPLATE.md) and link the assigned issue.
- List each check and its result under `Checks`, and back up GPU fleet claims with a [live test](DEVELOPMENT.md#live-tests).
- Leave the confirmation box unchecked so the user can inspect the diff, check the box, and mark the PR ready.
- If the issue doesn't have a `test:` label, add the matching label for your changed paths from [Live tests](DEVELOPMENT.md#live-tests).
- After your latest push, add `test: GPU results accepted` once the description lists passing results and the tested commit SHA. Never add `test: GPU test waived`.
- For review feedback beyond a small fix, run `gh pr ready --undo`. Make the changes, rerun the relevant package tests, and ask the reviewer to mark the PR ready again.
