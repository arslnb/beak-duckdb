"""Build an unsigned local macOS test module with an existing matching DuckDB SDK."""

import argparse
import platform
import re
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prefix", type=Path, default=Path("/opt/homebrew"))
    parser.add_argument(
        "--offline-fixture", action="store_true", help="Link the test double instead of HTTP."
    )
    args = parser.parse_args()
    if sys.platform != "darwin":
        parser.error("Use DuckDB's CMake build on other platforms.")
    prefix = args.prefix.resolve()
    sdk = (prefix / "opt/duckdb").resolve()
    binary = sdk / "bin/duckdb"
    version = subprocess.check_output([binary, "--version"], text=True).split()[0]
    if not re.fullmatch(r"v1\.3\.2", version):
        parser.error("This local SDK check is for DuckDB v1.3.2. Use CMake with other versions.")
    arch = {"arm64": "osx_arm64", "x86_64": "osx_amd64"}[platform.machine()]
    name = "fixture" if args.offline_fixture else "release"
    work = ROOT / "build/native" / name
    work.mkdir(parents=True, exist_ok=True)
    output = work / "beak.duckdb_extension"
    sources = [
        "native/extension.cpp",
        "native/planner.cpp",
        "native/test_decisions.cpp" if args.offline_fixture else "native/provider.cpp",
    ]
    flags = [
        "clang++",
        "-std=c++17",
        "-fPIC",
        "-O1",
        "-dynamiclib",
        "-Isrc/include",
        "-Inative",
        "-isystem",
        str(sdk / "include"),
        "-isystem",
        str(prefix / "include"),
        "-Wl,-install_name,@rpath/beak.duckdb_extension",
    ]
    libs = [sdk / "lib/libduckdb.dylib", prefix / "opt/cjson/lib/libcjson.a"]
    if not args.offline_fixture:
        libs.append("-lcurl")
    subprocess.run([*flags, *sources, *libs, "-o", output], cwd=ROOT, check=True)
    # Same ordered fields and empty signature area as DuckDB's append_metadata.cmake.
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    fields = ["4", arch, version, project["version"], "CPP", "", "", ""]
    with output.open("ab") as file:
        file.write(b"\x00\x93\x04\x10duckdb_signature\x80\x04")
        for field in reversed(fields):
            file.write(field.encode("ascii").ljust(32, b"\x00"))
        file.write(bytes(256))
    print(output)


if __name__ == "__main__":
    main()
