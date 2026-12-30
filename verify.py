"""Run from a clean source directory with python3.12 -ISB verify.py [artifact-directory]."""

import base64
import csv
import hashlib
import io
import json
import stat
import sys
import tarfile
import types
import unittest
import zipfile
from pathlib import Path

if not (
    sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode and __debug__
):
    raise RuntimeError("Run with python3.12 -ISB and assertions enabled")
root = Path(__file__).resolve().parent
manifest_path = root / "release-inputs.json"
assert not manifest_path.is_symlink()
manifest = json.loads(manifest_path.read_text())
expected = set(manifest["sources"]) | {"release-inputs.json"}
observed = set()
for folder, dirs, files in root.walk():
    if folder == root and ".git" in dirs and len(sys.argv) == 1:
        # Source-only checks can run inside a normal local checkout. Archive checks
        # require an explicit clean export, without any version-control metadata.
        meta = root / ".git"
        assert (
            not meta.is_symlink()
            and (meta / "HEAD").is_file()
            and (meta / "objects").is_dir()
        )
        dirs.remove(".git")
    for name in dirs:
        d = folder / name
        assert not d.is_symlink()
        assert any(k.startswith(d.relative_to(root).as_posix() + "/") for k in expected)
    for name in files:
        f = folder / name
        assert not f.is_symlink() and f.is_file()
        observed.add(f.relative_to(root).as_posix())
assert observed == expected and len(observed) == 52, "Source file set changed"


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


for name, sha in manifest["sources"].items():
    assert digest(root / name) == sha, name


# Keep runtime image inputs compatible with builders that lack Dockerfile
# frontend extensions. The Linux job independently checks final modes and bytes.
for recipe in ("Dockerfile", "deploy/google.Dockerfile", "deploy/test.Dockerfile"):
    copies = [
        line.split() for line in (root / recipe).read_text().splitlines()
        if line.lstrip().upper().startswith("COPY ")
    ]
    assert copies and all(not line[1].startswith("--") for line in copies), recipe


def block(event, args):
    if event.startswith(("socket.", "subprocess.", "os.exec", "os.spawn", "os.system")):
        raise AssertionError("External calls prohibited during replay")


sys.addaudithook(block)
assert len(sys.argv) in (1, 2)
dist = Path(sys.argv[1]).absolute() if len(sys.argv) == 2 else None
if dist:
    assert dist.is_dir() and not dist.is_symlink()
    assert len(manifest["artifacts"]) == 6
    assert {p.name for p in dist.iterdir()} == set(manifest["artifacts"])
    for filename, sha in manifest["artifacts"].items():
        f = dist / filename
        assert not f.is_symlink() and f.is_file() and f.stat().st_size < 200000
        assert digest(f) == sha, filename


def check(name, version, example, test):
    source = root / "packages" / name.replace("_", "-")
    prefix = name + "-" + version
    module = name + "/__init__.py"
    source_module = source / "src" / module
    location = source / "src"
    if dist:
        location = dist / (prefix + "-py3-none-any.whl")
        with zipfile.ZipFile(location) as z:
            info = prefix + ".dist-info/"
            assert sorted(x.filename for x in z.infolist() if not x.is_dir()) == sorted(
                [module, info + "METADATA", info + "RECORD", info + "WHEEL"]
            )
            assert sorted(x.filename for x in z.infolist() if x.is_dir()) == sorted(
                [name + "/", info]
            )
            assert all(not stat.S_ISLNK(x.external_attr >> 16) for x in z.infolist())
            data = list(csv.reader(io.StringIO(z.read(info + "RECORD").decode())))
            assert sorted(row[0] for row in data) == sorted(
                x.filename for x in z.infolist() if not x.is_dir()
            )
            for filename, encoded, size in data:
                if filename == info + "RECORD":
                    assert not encoded and not size
                    continue
                payload = z.read(filename)
                checksum = (
                    base64.urlsafe_b64encode(hashlib.sha256(payload).digest())
                    .decode()
                    .rstrip("=")
                )
                assert int(size) == len(payload) and encoded == "sha256=" + checksum
            assert z.read(module) == source_module.read_bytes()
        original = [
            p.relative_to(source).as_posix() for p in source.rglob("*") if p.is_file()
        ]
        with tarfile.open(dist / (prefix + ".tar.gz")) as t:
            assert all(m.isfile() or m.isdir() for m in t)
            dirs = ["src", "src/" + name]
            if test:
                dirs.extend(["examples", "tests"])
            assert sorted(m.name for m in t if m.isdir()) == sorted(
                [prefix] + [prefix + "/" + d for d in dirs]
            )
            expected = original + ["PKG-INFO", "pyproject.toml.orig"]
            assert sorted(m.name for m in t if m.isfile()) == sorted(
                prefix + "/" + k for k in expected
            )
            for f in original:
                path = f if f != "pyproject.toml" else "pyproject.toml.orig"
                assert (
                    t.extractfile(prefix + "/" + path).read()
                    == (source / f).read_bytes()
                )
    if test is None:
        # Optional dependency tests run in the separate reader image.
        if dist:
            print(name, "wheel and source archive verified")
        return
    sys.path.insert(0, str(location))
    tests = source / "tests" / test
    suite = types.ModuleType(name + "_contracts")
    sys.modules[suite.__name__] = suite
    exec(compile(tests.read_bytes(), test, "exec"), suite.__dict__)
    result = unittest.TextTestRunner(stream=sys.stderr, verbosity=0).run(
        unittest.defaultTestLoader.loadTestsFromModule(suite)
    )
    assert result.wasSuccessful() and not result.skipped
    assert (
        result.testsRun == {"dataset_pointer_core": 10, "dataset_hub_preview": 11}[name]
    )
    assert Path(sys.modules[name].__file__) == location / module
    print(name, result.testsRun, "contracts passed")
    demo = source / "examples" / example
    exec(compile(demo.read_bytes(), example, "exec"), {"__name__": "__main__"})


check("hub_google_auth", "0.1.0.dev1", None, None)
check("dataset_pointer_core", "0.1.0a2", "rain.py", "test_contract.py")
check("dataset_hub_preview", "0.1.0.dev1", "garden.py", "test_hub.py")


def verify_reference():
    import dataset_hub_preview
    import dataset_pointer_core

    assert dataset_hub_preview.Dataset is dataset_pointer_core.Dataset
    print("Shared engine identity verified")

    # Use the same trusted-host adapter with the selected package pair.
    sys.path.insert(0, str(root))
    from reference.demo import demo
    from reference.test_sqlite_store import SQLiteContracts

    suite = unittest.defaultTestLoader.loadTestsFromTestCase(SQLiteContracts)
    outcome = unittest.TextTestRunner(stream=sys.stderr, verbosity=0).run(suite)
    assert outcome.wasSuccessful() and not outcome.skipped and outcome.testsRun == 12
    assert Path(dataset_hub_preview.__file__).is_relative_to(dist or root / "packages")
    assert Path(dataset_pointer_core.__file__).is_relative_to(dist or root / "packages")
    print("SQLite", outcome.testsRun, "contracts passed")
    demo()


verify_reference()
