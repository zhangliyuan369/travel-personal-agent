from pathlib import Path

import yaml


ROOT = Path(__file__).parents[1]


def test_console_assets_are_present_and_use_session_scoped_token_storage():
    frontend = ROOT / "frontend"
    for name in ("index.html", "styles.css", "app.js", "nginx.conf", "Dockerfile"):
        assert (frontend / name).is_file()
    app = (frontend / "app.js").read_text(encoding="utf-8")
    assert "/api/v1/plans" in app
    assert "/api/v1/executions/" in app
    assert "sessionStorage" in app
    assert "localStorage" not in app


def test_compose_exposes_private_web_console_and_api_proxy():
    compose = yaml.safe_load((ROOT / "compose.yaml").read_text(encoding="utf-8"))
    web = compose["services"]["web"]
    assert web["ports"] == ["127.0.0.1:8080:8080"]
    assert web["depends_on"]["api"]["condition"] == "service_healthy"
    nginx = (ROOT / "frontend" / "nginx.conf").read_text(encoding="utf-8")
    assert "proxy_pass http://api:8000" in nginx
    assert "proxy_set_header Authorization" in nginx
