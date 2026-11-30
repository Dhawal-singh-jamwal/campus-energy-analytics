"""Build the code artifact shared by Lambda and the EC2 worker."""

import argparse
from hashlib import sha256
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parent.parent


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, default=ROOT / "build")
    target = parser.parse_args().directory
    target.mkdir(parents=True, exist_ok=True)
    scratch = target / "campus-energy.zip"
    files = sorted(path for path in (ROOT / "campus_energy").iterdir() if path.suffix in {".py", ".html", ".js", ".css"})
    with ZipFile(scratch, "w", compression=ZIP_DEFLATED) as archive:
        for path in files:
            info = ZipInfo(path.relative_to(ROOT).as_posix())
            archive.writestr(info, path.read_bytes(), compress_type=ZIP_DEFLATED)
    destination = target / f"campus-energy-{sha256(scratch.read_bytes()).hexdigest()[:16]}.zip"
    scratch.replace(destination)
    print(destination)


if __name__ == "__main__":
    main()
