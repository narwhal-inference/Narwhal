# Releasing

## Set up publishing

1. On PyPI, add a trusted publisher for `narwhal-inference` with repository `narwhal-inference/Narwhal`, workflow `release.yml`, and environment `pypi`.
2. In the GitHub repository settings, create the `pypi` environment, require maintainer approval, and restrict deployments to `main`.
3. Set the `NARWHAL_RELEASES_ENABLED` repository variable to `true`.
4. Enable public packages in the GitHub organization settings. Make the `narwhal`, `narwhal-host`, and `charts/narwhal` packages public. Grant the `Narwhal` repository the `Write` role under each package's Actions access.

## Publish a release

1. Check the target version in the Release Please pull request. To override it, add a `Release-As: <version>` footer to the next squash commit on `main`.
2. Review the compiled release notes in the PR description and `CHANGELOG.md`. To adjust wording before release, edit the fragments in `changelog.d/` on `main` so Release Please keeps your edits across rebuilds. Without a fragment, Release Please skips `## [<version>]` in `CHANGELOG.md` and lists raw commits instead of `Added`, `Changed`, or `Fixed`. Merge a fragment into `main` and wait for the release PR to refresh. The release workflow rejects versions without release notes.
3. Merge the release PR once checks pass.
4. Check that the container images, Helm chart, and release manifest are public on GitHub.
5. Approve the `pypi` deployment job.

## Retry a release

Rerun failed jobs on an existing run:

```bash
gh run rerun <run-id> --failed
```

Or dispatch a new run from the full 40-character SHA of the release commit:

```bash
gh workflow run release.yml -f release_sha=<commit>
```

## Test the release workflow

Install Docker with `buildx`, then run:

```bash
make release-dry-run
```
