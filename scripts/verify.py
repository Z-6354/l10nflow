"""Run the M4-M7 local gates and record reproducible working-tree evidence, without downloading."""

import hashlib
import json
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from l10n_platform.storage.db import SCHEMA_VERSION

ROOT = Path(__file__).resolve().parents[1]


def run(command: list[str]) -> str:
    print("Running:", " ".join(command), flush=True)
    response = subprocess.run(command, cwd=ROOT, text=True, capture_output=True, timeout=120)
    print(response.stdout, end="")
    if response.stderr:
        print(response.stderr, file=sys.stderr, end="")
    if response.returncode:
        raise SystemExit(response.returncode)
    return response.stdout.strip()


def main():
    gates = {}
    commands = {
        "integration_tests": [sys.executable, "-m", "pytest", "-q"],
        "python_lint": [sys.executable, "-m", "ruff", "check", "src", "tests", "scripts"],
        "python_format": [
            sys.executable,
            "-m",
            "ruff",
            "format",
            "--check",
            "src",
            "tests",
            "scripts",
        ],
        "backend_contracts": [sys.executable, "scripts/export_contracts.py", "--check"],
        "web_production_build": ["corepack", "pnpm", "--dir", "web", "build"],
        "web_format": ["corepack", "pnpm", "--dir", "web", "format:check"],
        "web_client_tests": ["corepack", "pnpm", "--dir", "web", "test"],
    }
    for name, command in commands.items():
        gates[name] = {"status": "passed", "output": run(command)}
    with tempfile.TemporaryDirectory(prefix="l10nflow-contract-") as temp:
        target = Path(temp) / "generated.ts"
        run(
            [
                "corepack",
                "pnpm",
                "--dir",
                "web",
                "exec",
                "openapi-typescript",
                "../openapi/admin-v1.json",
                "-o",
                str(target),
            ]
        )
        if target.read_bytes() != (ROOT / "web/src/api/generated.ts").read_bytes():
            raise SystemExit("TypeScript contract drift; run pnpm --dir web generate")
    gates["typescript_contracts"] = {"status": "passed"}
    paths = []
    for directory in [
        "src",
        "tests",
        "scripts",
        "schemas",
        "openapi",
        "web/src",
        "web/tests",
        "docs",
        "builtin",
        "adapters",
        "deploy",
    ]:
        paths.extend(
            p
            for p in (ROOT / directory).rglob("*")
            if p.is_file()
            and "__pycache__" not in p.parts
            and not p.name.startswith("verification-")
        )
    paths.extend(
        ROOT / p
        for p in [
            "pyproject.toml",
            "uv.lock",
            ".python-version",
            ".gitignore",
            ".env.example",
            "README.md",
            "web/package.json",
            "web/pnpm-lock.yaml",
            "web/tsconfig.json",
            "web/vite.config.ts",
            "web/index.html",
            "web/.prettierignore",
        ]
    )
    hashes = {
        str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(paths)
    }
    tree_digest = hashlib.sha256(
        json.dumps(hashes, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    baseline = run(["git", "rev-parse", "HEAD"])
    receipt = {
        "milestone": "M4-M7 local",
        "scope": "local core acceptance; no external publication",
        "verified_at": datetime.now(UTC).isoformat(),
        "baseline_commit": baseline,
        "implementation_commit": None,
        "schema_version": SCHEMA_VERSION,
        "working_tree_sha256": tree_digest,
        "checks": gates,
        "files_sha256": hashes,
        "not_verified": [
            "browser interactions",
            "cn2 network",
            "GitHub permissions/repositories",
            "real model calls",
            "T3 GT extraction against pinned toolchain",
            "resource pool administration UI",
            "build runners and signed packaging",
            "GitHub Release publishing",
            "Web deployment adapter",
            "public project page and statistics UI",
            "build runners",
            "release signing",
            "production deployment",
            "Windows/Android/Linux installation",
            "real platform signing and runners",
            "real upstream discovery and unattended end-to-end loop",
            "in-place restore and revocation high-water",
        ],
    }
    output = ROOT / "docs/verification-m4-m7.json"
    output.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n")
    print(f"M4-M7 evidence: {output.relative_to(ROOT)}; working tree sha256:{tree_digest}")


if __name__ == "__main__":
    main()
