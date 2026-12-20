"""Build twice and test both Python distributions offline, without publishing."""

import argparse
import hashlib
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONFIG = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
PROJECT = CONFIG["project"]
PACKAGE = PROJECT["name"].replace("-", "_") + "-" + PROJECT["version"]


def run(*args, cwd=ROOT):
    env = os.environ.copy()
    for key in (
        "PYTHONPATH",
        "PYTHONHOME",
        "VIRTUAL_ENV",
        "TYPESAFE_API_KEY",
        "OPENAI_API_KEY",
        "UV_PUBLISH_TOKEN",
        "TWINE_USERNAME",
        "TWINE_PASSWORD",
    ):
        env.pop(key, None)
    env.update(
        PYTHONUTF8="1",
        PYTHONNOUSERSITE="1",
        UV_OFFLINE="1",
        UV_PYTHON_DOWNLOADS="never",
        SOURCE_DATE_EPOCH="1580601600",  # Hatchling's reproducible-build epoch
    )
    if args[0] in {"uv", "uvx"}:
        args = (args[0], "--offline", "--no-python-downloads", *args[1:])
    subprocess.run(args, cwd=cwd, env=env, check=True)


def runtime_files():
    """Use the tracked manifest when available, or Hatch's includes in a source snapshot."""
    if (ROOT / ".git").exists():
        tracked = subprocess.check_output(["git", "ls-files", "-z", "--", "beak"], cwd=ROOT)
        paths = [ROOT / name for name in tracked.decode().split("\0") if name]
    else:
        includes = CONFIG["tool"]["hatch"]["build"]["include"]
        paths = [path for pattern in includes for path in ROOT.glob(pattern.lstrip("/"))]
    if not paths or any(not path.is_file() or path.is_symlink() for path in paths):
        raise ValueError("Expected regular runtime files in beak/")
    return {path.relative_to(ROOT).as_posix(): path.read_bytes() for path in paths}


def audit(wheel, source):
    """Match both packages byte-for-byte to the runtime files in the source tree."""
    files = runtime_files()
    with zipfile.ZipFile(wheel) as archive:
        expected = set(files) | {
            PACKAGE + ".dist-info/" + name
            for name in ("METADATA", "WHEEL", "entry_points.txt", "RECORD", "licenses/LICENSE")
        }
        actual = set(archive.namelist())
        if actual != expected or len(actual) != len(archive.namelist()):
            raise ValueError(f"Unexpected wheel manifest: {actual ^ expected}")
        if archive.read(PACKAGE + ".dist-info/licenses/LICENSE") != (ROOT / "LICENSE").read_bytes():
            raise ValueError("Incorrect license in wheel")
        metadata = archive.read(PACKAGE + ".dist-info/METADATA")
        if b"License-Expression: MIT" not in metadata:
            raise ValueError("Missing MIT license metadata")
        for name, content in files.items():
            if archive.read(name) != content:
                raise ValueError(f"Wheel differs from checkout: {name}")

    with tarfile.open(source) as archive:
        expected = {
            PACKAGE + "/" + name
            for name in [*files, ".gitignore", "LICENSE", "pyproject.toml", "README.md", "PKG-INFO"]
        }
        actual = set(archive.getnames())
        if actual != expected or len(actual) != len(archive.getnames()):
            raise ValueError(f"Unexpected source manifest: {actual ^ expected}")
        for member in archive:
            if not member.isfile():
                raise ValueError(f"Non-file member: {member.name}")
            name = member.name.split("/", 1)[1]
            expected = metadata if name == "PKG-INFO" else (ROOT / name).read_bytes()
            if archive.extractfile(member).read() != expected:
                raise ValueError(f"Source differs from checkout: {name}")
    print(f"Both archives match {len(files)} runtime files.", flush=True)


def exercise(artifact, target, python, constraints):
    # Execute outside the project so an editable checkout cannot hide a bad wheel.
    print(f"Testing {artifact.name} on {python}", flush=True)
    target.mkdir()
    env = target / "env"
    run("uv", "venv", "--python", python, env, cwd=target)
    scripts = env / ("Scripts" if os.name == "nt" else "bin")
    suffix = ".exe" if os.name == "nt" else ""
    executable = scripts / ("python" + suffix)
    run(
        "uv",
        "pip",
        "install",
        "--python",
        executable,
        "--constraint",
        constraints,
        artifact,
        cwd=target,
    )
    run("uv", "pip", "check", "--python", executable, cwd=target)
    run(
        executable,
        "-I",
        "-c",
        """import sys
from importlib.metadata import version
from pathlib import Path
import beak
if not Path(beak.__file__).resolve().is_relative_to(Path(sys.prefix).resolve()):
    raise SystemExit("Imported Beak from outside the isolated environment")
if version(sys.argv[1]) != sys.argv[2] or not callable(beak.install):
    raise SystemExit("Unexpected installed distribution or missing beak.install")
""",
        PROJECT["name"],
        PROJECT["version"],
        cwd=target,
    )
    run(scripts / ("beak" + suffix), "--help", cwd=target)
    suite = target / "tests"
    suite.mkdir()
    for test in (ROOT / "tests").glob("*.py"):
        shutil.copyfile(test, suite / test.name)
    if not (suite / "test_public_api.py").is_file():
        raise ValueError("Missing CLI and beak.install integration tests")
    run(executable, "-m", "unittest", "discover", "-s", "tests", cwd=target)


def build(output):
    run("uv", "build", "--out-dir", output)
    wheel = output / (PACKAGE + "-py3-none-any.whl")
    source = output / (PACKAGE + ".tar.gz")
    audit(wheel, source)
    return wheel, source


def checksums(artifacts):
    return "".join(
        f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}\n" for path in artifacts
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--python",
        action="append",
        help="Interpreter for installation tests. Repeat to check multiple versions.",
    )
    parser.add_argument("--out", type=Path, default=ROOT / "dist")
    args = parser.parse_args()
    for exe, source in (
        ("uv", "https://docs.astral.sh/uv/"),
        ("uvx", "https://docs.astral.sh/uv/"),
        ("node", "https://nodejs.org/"),
    ):
        if not shutil.which(exe):
            parser.error(f"Missing {exe}. Source: {source}")
    run("uv", "lock", "--check")
    run("uvx", "ruff", "check", "beak", "tests", "scripts")
    for script in sorted((ROOT / "beak/static").glob("*.js")):
        run("node", "--check", script)
    with tempfile.TemporaryDirectory() as folder:
        tmp = Path(folder)
        constraints = tmp / "constraints.txt"
        run(
            "uv",
            "export",
            "--frozen",
            "--no-dev",
            "--no-emit-project",
            "--no-hashes",
            "--output-file",
            constraints,
            "--quiet",
        )
        wheel, source = build(tmp / "build")
        manifest = checksums((wheel, source))
        if manifest != checksums(build(tmp / "repeat")):
            raise ValueError("Rebuilding the distributions changed their SHA-256 hashes")
        print("Two independent builds produced identical files.", flush=True)
        run("uvx", "twine", "check", "--strict", wheel, source)
        run("uvx", "check-wheel-contents", wheel)
        for index, python in enumerate(args.python or [sys.executable]):
            exercise(wheel, tmp / f"wheel-{index}", python, constraints)
            exercise(source, tmp / f"source-{index}", python, constraints)
        # Refuse to export stale builds if the source changed during testing.
        audit(wheel, source)
        args.out.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=args.out) as staging:
            staged = Path(staging)
            copies = [Path(shutil.copyfile(path, staged / path.name)) for path in (wheel, source)]
            if checksums(copies) != manifest:
                raise ValueError("Artifact changed after verification")
            sums = staged / "SHA256SUMS"
            sums.write_text(manifest, encoding="ascii", newline="\n")
            for path in [*copies, sums]:
                path.replace(args.out / path.name)
        print(f"Verified {args.out / 'SHA256SUMS'}\n{manifest}", end="")


if __name__ == "__main__":
    main()
