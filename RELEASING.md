# Releasing

## Set up publishing

1. On PyPI, add a trusted publisher for `narwhal-inference` with the repository `narwhal-inference/Narwhal`, the workflow `release.yml`, and the environment `pypi`.
2. On GitHub, create the `pypi` environment, require maintainer approval, and allow only `main` to deploy to it.
3. On GitHub, set the `NARWHAL_RELEASES_ENABLED` variable to `true`.
4. On GitHub, allow public packages in the organization's package settings. Make the `narwhal`, `narwhal-host`, and `charts/narwhal` packages public, and give the `Narwhal` repository the Write role under each package's Actions access.

## Publish a release

1. Check the version in the release pull request (PR). To change it, add a `Release-As: <version>` footer to the next squash commit on `main`.
2. Review the compiled release notes in the PR description and `CHANGELOG.md`. To tweak wording before releasing, edit the fragments in `changelog.d/` on `main` so Release Please keeps them across rebuilds. Suppose `CHANGELOG.md` doesn't have a `## [<version>]` section and the PR description lists raw commits instead of Added, Changed, or Fixed. Merge a fragment into `main`, then wait for the release PR to refresh. The release workflow rejects versions without release notes.
3. Merge the PR when its checks pass.
4. Check that the images, chart, and release manifest are public on GitHub.
5. Approve the `pypi` job.

## Retry a release

Rerun the failed jobs:

```bash
gh run rerun <run-id> --failed
```

Or start a new run from the release commit:

```bash
gh workflow run release.yml -f release_sha=<commit>
```

Replace `<commit>` with the full 40-character SHA of the release commit.

## Test the release workflow

You need Docker with buildx.

```bash
make release-dry-run
```
