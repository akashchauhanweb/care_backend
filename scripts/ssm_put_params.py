"""Push CARE's config + secrets into AWS SSM Parameter Store (SecureString).

The deployed Lambda reads these at startup (see config._load_ssm_parameters).
Values are read from the already-parsed app settings (your local .env) and sent
straight to SSM via the AWS CLI - they are never printed. Idempotent: re-running
overwrites in place.

Run from care_backend with the venv active:
    PYTHONPATH=. python scripts/ssm_put_params.py
Optional: --prefix /care/prod  --region us-east-2  --origins https://akashchauhanweb.github.io
Requires the AWS CLI configured (aws configure) with permission to write SSM.
"""
import argparse
import subprocess
import sys

from config import settings

DEFAULT_PREFIX = "/care/prod"
DEFAULT_REGION = "us-east-2"
# CORS origin for the deployed SPA (GitHub Pages serves under this host; the
# /care_web/ path is NOT part of the Origin header).
DEFAULT_ORIGINS = "https://akashchauhanweb.github.io"


def put(name: str, value: str, region: str) -> None:
    if value is None or value == "":
        print(f"  SKIP {name} (empty)")
        return
    subprocess.run(
        [
            "aws", "ssm", "put-parameter",
            "--name", name,
            "--value", value,
            "--type", "SecureString",
            "--overwrite",
            "--region", region,
        ],
        check=True,
        stdout=subprocess.DEVNULL,  # suppress the echo of Version/Tier
    )
    print(f"  OK   {name}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--prefix", default=DEFAULT_PREFIX)
    ap.add_argument("--region", default=DEFAULT_REGION)
    ap.add_argument("--origins", default=DEFAULT_ORIGINS,
                    help="CORS_ALLOWED_ORIGINS value for the deployed app")
    args = ap.parse_args()

    p = args.prefix.rstrip("/")
    params = {
        f"{p}/DB_HOST": settings.DB_HOST,
        f"{p}/DB_NAME": settings.DB_NAME,
        f"{p}/DB_USER": settings.DB_USER,
        f"{p}/DB_PASSWORD": settings.DB_PASSWORD,
        f"{p}/JWT_SECRET": settings.JWT_SECRET,
        f"{p}/CORS_ALLOWED_ORIGINS": args.origins,
    }
    print(f"Writing {len(params)} SecureString params under {p} in {args.region} ...")
    for name, value in params.items():
        put(name, value, args.region)
    print("Done. (DB_PORT/DB_SSL/JWT_ALGORITHM/JWT_EXPIRES use app defaults.)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
