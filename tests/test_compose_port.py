"""#1100: Compose's host port and the app's listen port have separate names.

`BUNCHA_AI_PORT` is the app's listen port inside the container; `BUNCHA_AI_HOST_PORT` is the host-side
published port. The mapping, the container environment and both healthchecks must agree, or a non-8000
deploy comes up healthy-looking and refuses every host connection.
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_compose_maps_the_host_port_to_the_app_listen_port():
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert '"${BUNCHA_AI_HOST_PORT:-8000}:${BUNCHA_AI_PORT:-8000}"' in compose
    assert "BUNCHA_AI_PORT: ${BUNCHA_AI_PORT:-8000}" in compose
    assert "os.environ.get('BUNCHA_AI_PORT','8000')" in compose


def test_image_healthcheck_probes_the_configured_listen_port():
    dockerfile = (ROOT / "Dockerfile.router").read_text(encoding="utf-8")
    assert "os.environ.get('BUNCHA_AI_PORT','8000')" in dockerfile


def test_env_example_names_both_ports():
    env = (ROOT / ".env.example").read_text(encoding="utf-8")
    assert "BUNCHA_AI_HOST_PORT=8000" in env
    assert "BUNCHA_AI_PORT=8000" in env
