# Semantic Versioning 2.0.0 reference

Adapted from [Semantic Versioning 2.0.0](https://semver.org/), originally authored by Tom Preston-Werner and licensed under [CC BY 3.0](https://creativecommons.org/licenses/by/3.0/). This summary paraphrases the specification; the linked specification is authoritative.

## Specification rules

1. Declare a public API in code or documentation. It should be precise and comprehensive.
2. A normal version is `X.Y.Z`, three nonnegative ASCII decimal integers without leading zeroes. Increment each numerically.
3. Once released, versioned contents must not be modified. Changes require a new version.
4. Major zero is initial development; anything may change and the public API should not be considered stable.
5. `1.0.0` defines the public API; subsequent increments communicate changes to it.
6. For major versions above zero, increment patch when only backward-compatible bug fixes are introduced. A bug fix is an internal change correcting incorrect behavior.
7. Increment minor for backward-compatible public functionality or public deprecation. It may also include substantial private functionality or improvements and patch changes. Reset patch to zero.
8. Increment major for backward-incompatible public API changes. It may include minor and patch changes. Reset minor and patch to zero.
9. A prerelease follows a hyphen and consists of nonempty dot-separated ASCII alphanumeric or hyphen identifiers. Numeric identifiers have no leading zeroes. Prereleases have lower precedence than the associated normal version and indicate instability and possible incompatibility with its intended contract.
10. Build metadata follows `+` and consists of nonempty dot-separated ASCII alphanumeric or hyphen identifiers. Numeric build identifiers may contain leading zeroes. Ignore metadata for precedence.
11. Compare major, minor and patch numerically. If equal, a normal version outranks a prerelease. Compare prerelease identifiers left to right: numeric identifiers compare numerically, nonnumeric identifiers compare lexically in ASCII order, and numeric identifiers rank below nonnumeric identifiers. If all shared identifiers match, the longer list ranks higher.

Examples: `2.9.0 < 2.10.0`, `2.0.0-rc.9 < 2.0.0-rc.10`, and `2.0.0-1 < 2.0.0-alpha < 2.0.0-alpha.1 < 2.0.0`. `2.0.0+001` and `2.0.0+002` have equal precedence. `2.0.0-rc.01`, `02.0.0`, `2.0` and `2.0.0+` are invalid. `v2.0.0` is a common tag name, while `2.0.0` is the version.

## Practical guidance from the FAQ

An initial release can begin at `0.1.0` and increment minor during initial development. Consider `1.0.0` when the API is stable and relied upon. Document deprecations and release them in a minor version before removal in a major release. If a minor release accidentally breaks compatibility, restore compatibility in a new minor release and document the offending version; never rewrite it. If users rely heavily on an accidental behavior, exercise judgment about the impact of restoring it. Dependency updates that leave the public API unchanged are compatible; the reason for the update informs patch versus minor. Dependency range syntax belongs to the package ecosystem, not SemVer itself.
