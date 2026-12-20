# Releasing Beak

Beak has two independent distribution paths. PyPI ships the Python package, CLI and playground. DuckDB Community Extensions builds native modules from public source. The native C++ binary built for local testing belongs in neither upload.

## Preflight

1. Use a reviewed, clean source tree. Check versions in `pyproject.toml`, `vcpkg.json`, `extension_config.cmake`, native extension metadata and the DuckDB descriptor. Update `uv.lock` if necessary.
2. Review the MIT license, author, font license, dependency manifests, provider disclosures, and every file intended for public distribution. Inspect the new repository's history before pushing anything.
3. Run the Python and native workflows on the intended public commit. Check Linux, macOS and Windows results. The workflows have no publishing jobs and need no inference keys. Keep logs free of credentials.
4. For optional live testing, first check account pricing, model access, request limits and an approved spend limit. Use only synthetic schemas and questions. A single question may generate several requests. All automated checks use offline decision fixtures or deliberately absent keys.

## Python candidate

The verifier uses Git when present, Python 3.11+, Node.js 22+, uv and uvx. It expects the target interpreters, locked dependencies, Hatchling, Ruff, Twine and check-wheel-contents to be present in the local tool caches. The hosted CI setup in `.github/workflows/package.yml` shows the prerequisites. The verifier itself runs offline.

```sh
python scripts/check_release.py --python 3.11 --python 3.12
(cd dist && shasum -a 256 -c SHA256SUMS)
```

The script builds twice, checks for identical SHA-256 hashes, verifies the archive manifests, checks metadata, installs both distributions into separate temporary environments outside the source directory, and runs the entire Python suite against each installation. It checks the CLI entry point, DuckDB SQL registration and Python API. A failure can leave previously verified files in `dist/`. Use only artifacts from a completed check.

## PyPI upload after approval

Confirm the project name and version are still available or controlled by the intended account. Review the two hashes and select the verified filenames explicitly. With an already authorized PyPI publishing identity, follow the [uv publishing guide](https://docs.astral.sh/uv/guides/package/). Keep credentials outside the checkout, shell history and logs.

```sh
uv publish dist/beak_duckdb-0.1.0-py3-none-any.whl dist/beak_duckdb-0.1.0.tar.gz
```

Compare the PyPI file hashes with `dist/SHA256SUMS`. In a fresh environment outside the checkout, install `beak-duckdb==0.1.0` from PyPI, run `beak --help`, and verify `beak.install` against a temporary DuckDB connection.

## DuckDB submission after approval

1. Publish only the reviewed release source in a dedicated public GitHub repository. Verify its default branch, history, license and availability without authentication.
2. Follow `NATIVE.md` to run the production and synthetic builds against the target DuckDB source. Run both hosted workflows on the final commit. Also run DuckDB's SQLLogicTest runner against `test/sql/beak.test`. Resolve build or test failures and repeat on the new commit.
3. Confirm `beak` is still available in the [DuckDB registry](https://github.com/duckdb/community-extensions). Check the supported version and platform names again. Set `repo.github` to the public owner and repository and `repo.ref` to its exact tested 40-character commit. Keep the descriptor separate from the commit it identifies.
4. Follow the [submission instructions](https://duckdb.org/community_extensions/documentation). Submit only `extensions/beak/description.yml` in a PR to `duckdb/community-extensions`. Resolve upstream validation, platform and maintainer feedback. The community build system handles signing and distribution.
5. Once the registry has published Beak, verify the signed release from a normal DuckDB session with unsigned loading disabled. Confirm the target version and platform match.

```sql
INSTALL beak FROM community;
LOAD beak;
SELECT beak_schema();
```
