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
