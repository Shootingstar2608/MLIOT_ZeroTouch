"""Build the private-round Docker image and matching source archive."""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "kit" / "team_agent"
METADATA = ROOT / "submission"
OUTPUT = ROOT / "dist" / "private-submission"
REPORT = METADATA / "bao_cao_ky_thuat.pdf"
IMAGE_LIMIT = 2 * 1024**3
ZIP_LIMIT = 1024**3
COPY_IGNORE = shutil.ignore_patterns(
    "__pycache__", "*.pyc", ".env", ".env.*", "*.pem", "*.key", "credentials*.json",
)


def source_hashes(root: Path) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*.py"))
    }


def run(command: list[str], *, cwd: Path | None = None) -> None:
    subprocess.run(command, cwd=cwd, check=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", default="vnpt-team-agent:private-2026")
    parser.add_argument(
        "--image-only", action="store_true",
        help="build and smoke-check the image without creating code.zip",
    )
    args = parser.parse_args()

    if not SOURCE.is_dir():
        raise SystemExit(f"Harness source directory is missing: {SOURCE}")
    if not args.image_only and not REPORT.is_file():
        raise SystemExit(
            "Missing required technical report: submission/bao_cao_ky_thuat.pdf. "
            "Add the final report, or use --image-only to build just the image."
        )

    OUTPUT.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="vnpt-private-submission-") as temp:
        context = Path(temp)
        shutil.copytree(SOURCE, context / "team_agent", ignore=COPY_IGNORE)
        for name in ("Dockerfile", "requirements.txt", "submission.json", "README.md"):
            shutil.copy2(METADATA / name, context / name)
        if REPORT.is_file() and not args.image_only:
            shutil.copy2(REPORT, context / REPORT.name)

        expected_hashes = source_hashes(context / "team_agent")
        run([
            "docker", "buildx", "build", "--platform", "linux/amd64", "--load",
            "--tag", args.tag, "--file", str(context / "Dockerfile"), str(context),
        ])

        details = subprocess.check_output([
            "docker", "image", "inspect", args.tag,
            "--format", "{{.Os}}/{{.Architecture}}|{{.Config.User}}|{{.Config.WorkingDir}}",
        ], text=True).strip()
        if details != "linux/amd64|65534:65534|/harness":
            raise SystemExit(f"Unexpected image settings: {details}")

        run([
            "docker", "run", "--rm", "--network", "none", args.tag,
            "python", "-c",
            "import os; from team_agent.agent import TeamAgent; "
            "assert os.getuid() == 65534; print(TeamAgent.name())",
        ])

        container_id = subprocess.check_output(
            ["docker", "create", "--network", "none", args.tag], text=True
        ).strip()
        try:
            extracted = context.parent / "image-team-agent"
            extracted.mkdir()
            run(["docker", "cp", f"{container_id}:/harness/team_agent/.", str(extracted)])
            if source_hashes(extracted) != expected_hashes:
                raise SystemExit("Harness source in the Docker image differs from the build context")
        finally:
            run(["docker", "rm", container_id])

        image_tar = OUTPUT / "image.tar"
        image_gz = OUTPUT / "image.tar.gz"
        run(["docker", "save", "--output", str(image_tar), args.tag])
        with image_tar.open("rb") as source, gzip.open(image_gz, "wb", compresslevel=6) as target:
            shutil.copyfileobj(source, target)
        image_tar.unlink()
        if image_gz.stat().st_size > IMAGE_LIMIT:
            raise SystemExit("image.tar.gz exceeds the 2 GB submission limit")

        if not args.image_only:
            code_zip = OUTPUT / "code.zip"
            with zipfile.ZipFile(code_zip, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                for path in sorted(context.rglob("*")):
                    if path.is_file():
                        archive.write(path, path.relative_to(context).as_posix())
            if code_zip.stat().st_size > ZIP_LIMIT:
                raise SystemExit("code.zip exceeds the 1 GB submission limit")
            manifest = json.loads((context / "submission.json").read_text(encoding="utf-8"))
            if manifest != {"agent_import_path": "team_agent.agent:TeamAgent"}:
                raise SystemExit("Unexpected submission.json agent import path")

        print(f"Image archive: {image_gz}")
        if not args.image_only:
            print(f"Source archive: {OUTPUT / 'code.zip'}")
        print(f"Harness Python files included: {len(expected_hashes)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
