from pathlib import Path

import yaml


def test_local_minio_matches_digest_exercised_by_storage_ci() -> None:
    root = Path(__file__).resolve().parents[1]

    def minio_image(filename: str) -> str:
        compose = yaml.safe_load((root / filename).read_text(encoding="utf-8"))
        return compose["services"]["minio"]["image"]

    production = minio_image("docker-compose.prod.yml")
    assert "@sha256:" in production
    assert minio_image("docker-compose.yml") == production
