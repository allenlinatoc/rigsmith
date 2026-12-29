# Updates and release management

Projects follow the active release by default. Updating Rigsmith makes the new release available to following projects, while pinned projects continue to use their selected release and saved profile.

## Check for and install updates

```sh
rigsmith check-update
rigsmith update
```

When activating from a Git checkout with an `origin` remote, Rigsmith uses that remote as the upstream unless you specify another one. If you activated from a downloaded copy, configure the upstream using the actual Git repository URL.

```sh
rigsmith update --upstream https://github.com/OWNER/REPOSITORY.git
```

Use `--branch BRANCH` to select a branch. Rigsmith retains a selected branch for subsequent updates to the same upstream. Changing the repository without specifying a branch selects the new repository's default branch.

Updates stage and validate the new release before activation. If a following project's profile becomes incompatible, the update stops with the previous release active. Releases are identified by a deterministic SHA-256 hash of their file paths and contents, with individual file hashes recorded in the release manifest. Archived releases remain available for pinning and rollback.

## Validate a release

```sh
rigsmith validate
```

Validation checks the active release's recorded file hashes and current component rules. Older archived releases remain usable under their compatibility rules when their recorded integrity can be verified. This preserves compatibility for pinned projects as the harness evolves.

[Documentation index](../README.md)
