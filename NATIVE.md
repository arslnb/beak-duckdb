# Native DuckDB extension

Beak registers four C++ functions in DuckDB. It uses the caller's active transaction and reads catalog metadata directly. It does not need Python, a sidecar process, database copies, or a network service on localhost. Use a trusted DuckDB database and trusted SQL. Avoid giving another user access to a session with your provider credentials.

## Build with DuckDB

The release target is **DuckDB v2.0.1**. C++ extension binaries must match the DuckDB version and platform that loads them. The build uses DuckDB's [C++ extension toolchain](https://duckdb.org/community_extensions/development), including its metadata footer. The local macOS fallback below is a separate compatibility check for one older SDK.

The following must already be available.

- [DuckDB source](https://github.com/duckdb/duckdb/tree/v2.0.1) checked out at the target tag, with the Git metadata needed for version detection.
- A C++17 compiler, [CMake and CTest](https://cmake.org/download/) 3.20 or newer, and a compatible build generator.
- [cJSON](https://github.com/DaveGamble/cJSON) and [libcurl with TLS](https://curl.se/libcurl/) with CMake packages. The root `vcpkg.json` declares both for [vcpkg](https://github.com/microsoft/vcpkg) builds. Use a pre-provisioned prefix or the vcpkg toolchain. Manifest-mode vcpkg can fetch and build dependencies.
- Python 3.11+ for the integration harness. The extension has no Python runtime dependency.

From the Beak source root, set `DUCKDB_SRC` to the separate DuckDB checkout. These commands assume CMake can already resolve the dependencies. Verify the checkout before setting the release version. DuckDB 2.0.1 otherwise derives a development version from the commit count, even at the release tag.

```sh
test "$(git -C "$DUCKDB_SRC" rev-parse HEAD)" = 8d78114e90a53823803660bf821f6073ac87da8c || exit 1
cmake -S "$DUCKDB_SRC" -B build/core \
  -DDUCKDB_EXTENSION_CONFIGS="$PWD/extension_config.cmake" \
  -DDUCKDB_EXPLICIT_VERSION=v2.0.1 -DEXTENSION_STATIC_BUILD=ON -DBUILD_SHELL=ON \
  -DBUILD_UNITTESTS=ON -DENABLE_UNITTEST_CPP_TESTS=OFF \
  -DCMAKE_BUILD_TYPE=Release -DBEAK_BUILD_TESTS=ON -DBEAK_TEST_FIXTURE=OFF
cmake --build build/core --config Release --parallel 2 \
  --target shell unittest beak_extension beak_loadable_extension beak_provider_tests beak_planner_tests
python scripts/ci_native.py --test-build build/core
```

With vcpkg, additionally supply `-DCMAKE_TOOLCHAIN_FILE="$VCPKG_ROOT/scripts/buildsystems/vcpkg.cmake"` and `-DVCPKG_MANIFEST_DIR="$PWD"` at first configure. Set a triplet matching the target. The native CI job uses this route on Linux, macOS and Windows. Standalone `cmake -S .` configures just the two unit test binaries. Configure DuckDB itself to produce the loadable extension.

The local `--test-build` command uses the existing build without fetching dependencies. It checks the CLI version, runs the two Beak CTest cases and the production CLI checks, stages the compiled module in DuckDB's local test directory, and runs `test/sql/beak.test` with DuckDB's own `unittest` SQLLogicTest runner. Skipped tests fail the check. The unrelated DuckDB C++ tests are disabled.

For full offline execution, repeat the configuration in a separate directory such as `build/fixture`, setting `-DBEAK_TEST_FIXTURE=ON`. Build just the loadable target there. Use the original production CLI and adjust the paths for multi-configuration generators.

```sh
cmake --build build/fixture --config Release --parallel 2 --target beak_loadable_extension
python scripts/test_native.py --offline-fixture build/fixture/extension/beak/beak.duckdb_extension \
  --duckdb build/core/duckdb
```

The harness uses isolated in-memory processes with keys removed, automatic extension installation and loading disabled, and an empty CLI init file. The production check verifies catalog discovery, key errors and the external access guard. The fixture replaces the entire HTTP client at link time. It exercises the same planner and DuckDB registration code. Never distribute the fixture module.

### Existing Homebrew SDK on Apple Silicon

For an existing matching DuckDB CLI, headers and shared library at Homebrew v1.3.2 with cJSON and the system curl SDK, a developer can run these local checks without CMake.

```sh
python scripts/build_local_macos.py
python scripts/test_native.py build/native/release/beak.duckdb_extension
python scripts/build_local_macos.py --offline-fixture
python scripts/test_native.py --offline-fixture build/native/fixture/beak.duckdb_extension
```

The fallback writes an unsigned developer module linked to the local DuckDB library. It cannot be loaded into the Python package's DuckDB 2.0.1 engine. Load your own local test module only in a disposable `duckdb -unsigned :memory:` session. Do not enable unsigned extensions in normal use.

## SQL and provider boundary

Load the exact module you built. These first statements do not contact providers.

```sql
LOAD '/absolute/path/to/beak.duckdb_extension';
CREATE TABLE readings(station VARCHAR, value DOUBLE);
INSERT INTO readings VALUES ('A', 2), ('A', 4), ('B', 8);
SELECT beak_schema();
```

`beak_schema()` returns JSON text showing current tables, available views, column types, primary keys and declared foreign keys. It reads no rows. Temporary names take precedence. A view whose column metadata is unavailable can be omitted until DuckDB binds it. Use a single-level active schema. Unrelated schemas and attached databases are outside the planner's scope. Put the intended database and schema first with `USE`.

Configure credentials in the process environment before starting DuckDB. No secret is accepted as a SQL setting. The default provider mode is `jev`. Use `SET beak_provider='auto'` for recovery or `SET beak_provider='openai'` for OpenAI alone. The second argument overrides that setting for one call.

| Mode | Credential and request |
| --- | --- |
| `jev` | `TYPESAFE_API_KEY` authenticates HTTPS requests to `api.typesafe.ai/v1/systemone` for `jev-1.16.0`. |
| `openai` | `OPENAI_API_KEY` authenticates HTTPS requests to `api.openai.com/v1/responses`. The model defaults to `gpt-6.1-terra`. `BEAK_OPENAI_MODEL` can select a model supporting strict structured output. |
| `auto` | Jev first. A refusal, rejection or provider error starts an independent OpenAI attempt. Clarifications pause for an answer. |
| `compare` | `beak_plan` only. Run both independently and return Jev's plan with the OpenAI plan under `openai`. To execute and compare row sets, use the Python playground. |

The selected providers can receive the question and its literals, date, clarification choices, names and types of visible fields, relation and join information, possible operations, and compiled SQL for verification. No result rows or sampled values are sent by the native code. Names can themselves contain sensitive data. Filter values typed into a question can also appear in SQL. Credentials are sent in the respective authorization header. The native transport uses fixed HTTPS hosts and disables redirects and proxies. OpenAI requests specify `store=false`. DuckDB's external access switch must permit remote inference. See `README.md` for the Python-only category indexing options and direct text-to-SQL path.

Each call below can involve multiple paid requests. `beak_ask` runs at bind time, so preparing or explaining SQL can also generate requests. These are usage examples, separate from the offline tests.

```sql
SELECT beak_plan('Average value per station');
SELECT beak_sql('Average value per station', 'jev');
FROM beak_ask('Average value per station', 'jev', '{"dataset":"readings"}');
```

`beak_plan` returns JSON text with status, selected decisions, provider, and reported token usage. A clarification includes a key and allowed options. Repeat the question with a JSON object of selected keys and values as the third argument. Successful plans contain SQL. `beak_sql` returns that text, while `beak_ask` binds a single compiled SELECT as a typed subquery. Both stop on unaccepted plans. Ask one constant question per statement. Treat reported usage as diagnostic information, not a billing limit.

## Scope

The native compiler handles one SELECT with detail columns or grouped metrics, simple AND or OR filters, date buckets, inner and left joins, aggregate thresholds, ordering and limits. It searches declared and inferred join paths and checks a separate intent decision. It quotes identifiers and constructs conditions locally. Provider outputs are validated menu selections. Paths and intent checks can still be wrong. Inspect plans for consequential queries.

Native limits include 1–150 relations, 1,200 input fields, a shortlist of 180 fields for wide catalogs, 6,000 question bytes, 12 outputs, six input filters, two aggregate filters and six sort keys. Unsupported shapes can be declined. Native SQL runs under the caller's settings without automatic row or runtime caps. Python's larger compiler also covers multi-stage and window reports.
