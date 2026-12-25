# Dependency audit, December 22, 2026

The direct Python and JavaScript dependency pins were checked against the
[Python Package Index](https://pypi.org/) and the [npm registry](https://www.npmjs.com/).
The locks were refreshed within their declared dependency constraints. The
Python runtime is 3.15.3, and the JavaScript tooling uses Node 26.15.1 and
npm 12.2.3. Node 26 is the current LTS line; the npm `node` package's `latest`
tag points to a prerelease, so the audit checks the stable
[official Node release index](https://nodejs.org/dist/index.json) instead.
GScan 6.8.0 supports Node 26. The theme pins Chrome for Testing 159.0.8154.112.

Stylelint 18 and its standard configuration were upgraded together. Container
base images, uv, and GitHub Actions are pinned to current versions and immutable
digests or commit hashes. Upstream constraints can keep transitive dependencies
behind their individual latest releases; overriding them requires separate
compatibility and security review. The two npm dependency audits reported no
known vulnerabilities at the time of this check.

On December 23, a resolver dry run found newer compatible theme-tool
transitive versions. The lock now selects `minimatch` 11.0.22 and
`@isaacs/nonrecursive-glob-match` 1.1.10. The direct pins remained current.

The deployment pins Ghost 6.85.0, the latest compatible Ghost 6 image, along
with current Caddy, Tailscale, and MySQL 8.0 image digests. The Ghost update
was rehearsed by restoring an existing database and content backup into an
isolated network and starting the new image before production deployment.

## December 25 update

All direct pins match the current stable releases for the supported runtimes.
The Python locks now use rpds-py 2026.12.2. All locked Python libraries were
checked against non-yanked stable releases on PyPI. Stylelint is now 18.3.0.
The JavaScript locks include minimatch 11.0.23, @isaacs/nonrecursive-glob-match
1.1.11, and Ajv 6.15.1 where required. Both npm trees resolve to their newest
allowed versions. Their full and production-only audits found no known issues.
Several indirect dependencies still require older major versions, including
Ajv 6 for ESLint and Mingo 2 for GScan's query library.

The Python 3.15 slim base has a new digest. Node remains on the stable
26 line supported by GScan. The deployment keeps MySQL on the 8.0 line.
Ghost 6.85.1 passed an isolated database restore. The live deployment and
backup checks still pin Ghost 6.85.0. Update those pins together when
deploying the Ghost patch.
