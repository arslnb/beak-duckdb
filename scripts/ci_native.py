"""Test an existing production build, or configure both clients on a hosted runner."""

import argparse
import json
import os
import platform
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / "build" / "ci"
CORE = ROOT / "build" / "duckdb"
SUFFIX = ".exe" if os.name == "nt" else ""
VERSION = "v2.0.1"


def run(*command):
    subprocess.run(command, cwd=ROOT, check=True)


def locate(build, name):
    files = [
        p
        for p in build.rglob(name)
        if p.is_file()
        and not {"vcpkg_installed", "repository"}.intersection(p.relative_to(build).parts)
    ]
    if len(files) != 1:
        raise RuntimeError(f"Expected one {name} under {build}, got {files}")
    return files[0]


def test_production(build):
    cli = locate(build, "duckdb" + SUFFIX)
    module = locate(build, "beak.duckdb_extension")
    runner = locate(build, "unittest" + SUFFIX)
    version = subprocess.check_output([cli, "--version"], text=True).split()[0]
    if version != VERSION:
        raise RuntimeError(f"Expected {VERSION}, found {version}. Check DUCKDB_EXPLICIT_VERSION.")
    run(
        "ctest",
        "--test-dir",
        build / "extension/beak",
        "-C",
        "Release",
        "--no-tests=error",
        "--output-on-failure",
    )
    harness = [sys.executable, ROOT / "scripts/test_native.py", module, "--duckdb", cli]
    run(*harness)

    # DuckDB's runner resolves "require beak" from the build's local extension
    # directory. Stage the exact module checked above, including on multi-config builds.
    target = (build / "duckdb_platform_out").read_text().strip()
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", target):
        raise RuntimeError("Unexpected DuckDB platform")
    staged = build / "repository" / VERSION / target / module.name
    staged.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(module, staged)
    test = (ROOT / "test/sql/beak.test").read_text(encoding="utf-8")
    expected = len(re.findall(r"^(?:statement|query) ", test, re.MULTILINE))
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper() not in {"TYPESAFE_API_KEY", "OPENAI_API_KEY", "LOCAL_EXTENSION_REPO"}
        and not k.upper().startswith("DUCKDB_TEST_")
    }
    result = subprocess.run(
        [runner, "--stdin", "--emit-test-events", "--emit-on-skip"],
        check=False,
        input=test,
        env=env,
        text=True,
        encoding="utf-8",
        cwd=build,
        stderr=subprocess.STDOUT,
        stdout=subprocess.PIPE,
        timeout=90,
    )
    print(result.stdout, flush=True)
    result.check_returncode()
    # A missing extension can be reported as a successful skipped suite.
    events = [
        json.loads(line.split("[TEST_EVENT] ", 1)[1])
        for line in result.stdout.splitlines()
        if "[TEST_EVENT] " in line
    ]
    ends = [event for event in events if event["event"] == "end"]
    if (
        len(ends) != 1
        or not expected
        or ends[0]["status"] != "ok"
        or ends[0]["passes"] != expected
        or ends[0]["fails"]
        or ends[0]["skip-mode"]
        or ends[0].get("partial-skip-reasons")
        or "[SKIP_TEST]" in result.stdout
    ):
        raise RuntimeError(f"Expected {expected} successful SQLLogicTest checks, saw {ends}")
    return harness


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--test-build", type=Path, help="Check an already built DuckDB tree offline"
    )
    args = parser.parse_args()
    if args.test_build:
        test_production(args.test_build.resolve(strict=True))
        return
    # Keep SDK provisioning and dependency resolution confined to hosted runners.
    if os.environ.get("GITHUB_ACTIONS") != "true":
        raise SystemExit("This helper is for GitHub Actions. See NATIVE.md for local builds.")
    vcpkg = Path(os.environ["VCPKG_INSTALLATION_ROOT"]) / "scripts/buildsystems/vcpkg.cmake"
    if not vcpkg.is_file():
        raise SystemExit("Runner needs the vcpkg toolchain from https://github.com/microsoft/vcpkg")
    triplet = {
        # DuckDB 2.0.1 uses MultiThreaded (/MT) on MSVC.
        "Windows": "x64-windows-static",
        "Linux": "x64-linux",
        "Darwin": "arm64-osx" if platform.machine() == "arm64" else "x64-osx",
    }[platform.system()]
    configure = [
        "cmake",
        "-S",
        CORE,
        "-B",
        BUILD,
        "-DCMAKE_BUILD_TYPE=Release",
        f"-DDUCKDB_EXPLICIT_VERSION={VERSION}",
        "-DBUILD_UNITTESTS=ON",
        "-DENABLE_UNITTEST_CPP_TESTS=OFF",
        "-DBUILD_SHELL=ON",
        "-DEXTENSION_STATIC_BUILD=ON",
        "-DBEAK_BUILD_TESTS=ON",
        f"-DCMAKE_TOOLCHAIN_FILE={vcpkg.as_posix()}",
        f"-DVCPKG_MANIFEST_DIR={ROOT.as_posix()}",
        f"-DVCPKG_TARGET_TRIPLET={triplet}",
        f"-DDUCKDB_EXTENSION_CONFIGS={(ROOT / 'extension_config.cmake').as_posix()}",
    ]
    build = ["cmake", "--build", BUILD, "--config", "Release", "--parallel", "2", "--target"]
    run(*configure, "-DBEAK_TEST_FIXTURE=OFF")
    run(*build, "beak_provider_tests", "beak_planner_tests")
    run(*build, "shell", "unittest", "beak_extension", "beak_loadable_extension")
    sql = test_production(BUILD)
    # This re-link changes the backend in the disposable CI directory only.
    run(*configure, "-DBEAK_TEST_FIXTURE=ON")
    run(*build, "beak_loadable_extension")
    run(*sql, "--offline-fixture")


if __name__ == "__main__":
    main()
