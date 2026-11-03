import json

import pytest

from cost_engine.estimator import estimate_monthly_waste
from utils.config import Config


def test_estimate_monthly_waste():
    resources = [
        {"type": "EBS", "region": "us-east-1", "id": "vol-1", "size_gb": 50},
        {
            "type": "EC2",
            "region": "us-east-1",
            "id": "i-1",
            "instance_type": "t3.micro",
        },
        {"type": "ELB", "region": "us-east-1", "id": "lb-1"},
        {"type": "RDS", "region": "us-east-1", "id": "db-1"},
    ]

    estimated, total = estimate_monthly_waste(resources)

    assert len(estimated) == 4
    assert total > 0
    assert estimated[0]["monthly_cost"] == 5.0  # 50GB * $0.10


def test_pricing_json_override(monkeypatch):
    monkeypatch.delenv("PRICING_FILE", raising=False)
    monkeypatch.setenv(
        "PRICING_JSON", json.dumps({"EBS": 1, "EC2": {"t3.micro": 99}, "ELB": 2})
    )
    resources = [{"type": "EBS", "region": "us-east-1", "id": "vol-1", "size_gb": 2}]

    estimated, total = estimate_monthly_waste(resources)

    assert total == 2
    assert estimated[0]["monthly_cost"] == 2


def test_pricing_file_override(monkeypatch, tmp_path):
    monkeypatch.delenv("PRICING_JSON", raising=False)
    pricing = {"EBS": 0.5, "EC2": {"t3.micro": 10}, "ELB": 2}
    path = tmp_path / "pricing.json"
    path.write_text(json.dumps(pricing), encoding="utf-8")
    monkeypatch.setenv("PRICING_FILE", str(path))

    resources = [{"type": "EBS", "region": "us-east-1", "id": "vol-1", "size_gb": 2}]
    estimated, total = estimate_monthly_waste(resources)

    assert total == 1
    assert estimated[0]["monthly_cost"] == 1


def test_unused_rds_scalar_override_is_rejected(monkeypatch):
    monkeypatch.setenv("PRICING_JSON", '{"RDS":120}')
    with pytest.raises(ValueError, match="RDS scalar pricing is unused"):
        Config.load()
