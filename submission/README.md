# VNPT Track 2 private submission

The submission archive uses `team_agent.agent:TeamAgent`. The package script
copies the current source from `kit/team_agent/` into a clean build context,
then uses that same copy in both `code.zip` and the Docker image.

## Build and package

From the repository root, with Docker Buildx available:

```bash
python scripts/package_private_submission.py
```

For an image-only smoke build while the technical report is being prepared:

```bash
python scripts/package_private_submission.py --image-only
```

Artifacts are written to `dist/private-submission/`. The full package command
requires `submission/bao_cao_ky_thuat.pdf`; add the final report before creating
the code archive. The script verifies the image architecture, working directory,
unprivileged UID, network-isolated import smoke check, and source-tree hash match.

To rebuild the image from an extracted `code.zip`:

```bash
docker buildx build --platform linux/amd64 --load -t vnpt-team-agent:private-2026 .
docker save vnpt-team-agent:private-2026 | gzip > image.tar.gz
```

Do not put `.env.team`, API keys, task archives, job results, or private task
data in the submission context. The Dockerfile copies only `team_agent/`.
