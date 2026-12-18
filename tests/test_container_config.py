"""Static checks for the container release.

Docker is not required (or assumed) here: these tests read the Dockerfiles, compose file,
nginx config, and ignore rules and assert the security and reproducibility invariants the
release depends on. The Compose smoke test in CI exercises the real images.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml

from config.settings import Settings

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = yaml.safe_load((ROOT / "compose.yaml").read_text(encoding="utf-8"))
DOCKERFILE_API = (ROOT / "Dockerfile.api").read_text(encoding="utf-8")
DOCKERFILE_WEB = (ROOT / "Dockerfile.web").read_text(encoding="utf-8")
DOCKERFILE_STREAMLIT = (ROOT / "Dockerfile.streamlit").read_text(encoding="utf-8")
DOCKERFILES = [DOCKERFILE_API, DOCKERFILE_WEB, DOCKERFILE_STREAMLIT]
DOCKERFILE_IDS = ["api", "web", "streamlit"]
NGINX = (ROOT / "docker" / "nginx" / "default.conf").read_text(encoding="utf-8")
SERVICES: dict[str, dict[str, Any]] = COMPOSE["services"]
SECRET_NAME = re.compile(r"KEY|SECRET|TOKEN|PASSWORD|CREDENTIAL", re.IGNORECASE)


def _instructions(dockerfile: str, name: str) -> list[str]:
    joined = dockerfile.replace("\\\n", " ")  # fold backslash line continuations
    return [
        " ".join(line.split())
        for line in joined.splitlines()
        if line.strip().upper().startswith(name.upper() + " ")
    ]


def _stages(dockerfile: str) -> list[str]:
    return _instructions(dockerfile, "FROM")


# --- compose hardening ---------------------------------------------------------------------


def test_expected_services_and_profiles() -> None:
    assert set(SERVICES) == {"api", "web", "streamlit"}
    assert SERVICES["streamlit"]["profiles"] == ["streamlit"]
    assert "profiles" not in SERVICES["api"] and "profiles" not in SERVICES["web"]


@pytest.mark.parametrize("name", sorted(SERVICES))
def test_every_service_is_hardened(name: str) -> None:
    service = SERVICES[name]

    assert service["read_only"] is True
    assert service["cap_drop"] == ["ALL"]
    assert "no-new-privileges:true" in service["security_opt"]
    assert service["init"] is True
    assert service["restart"] == "unless-stopped"
    assert not service.get("privileged")
    assert service.get("network_mode") is None
    assert str(service.get("user", "10001")) not in {"0", "root"}
    assert "cap_add" not in service
    assert "/tmp" in service["tmpfs"][0]
    rendered = yaml.safe_dump(service)
    assert "docker.sock" not in rendered
    assert not re.search(r"^\s*-\s*[/.~][^:\n]*:", rendered, re.MULTILINE), "no host bind mounts"


def test_only_the_web_entry_points_are_published_and_only_on_loopback() -> None:
    assert "ports" not in SERVICES["api"]
    assert SERVICES["api"]["expose"] == ["8000"]
    for name in ("web", "streamlit"):
        for mapping in SERVICES[name]["ports"]:
            assert str(mapping).startswith("127.0.0.1:"), f"{name} must bind to loopback"


def test_secrets_are_interpolated_at_runtime_never_written_into_compose() -> None:
    for name, service in SERVICES.items():
        for variable, value in service.get("environment", {}).items():
            if SECRET_NAME.search(variable):
                assert str(value).startswith("${") and str(value).endswith(":-}"), (
                    f"{name}.{variable} must come from the environment, not a literal"
                )


def test_local_only_mode_and_model_key_are_runtime_switches_not_build_arguments() -> None:
    environment = SERVICES["api"]["environment"]

    assert environment["LOCAL_ONLY_MODE"] == "${LOCAL_ONLY_MODE:-false}"
    assert environment["GEMINI_API_KEY"] == "${GEMINI_API_KEY:-}"
    for service in SERVICES.values():
        assert "args" not in service.get("build", {}), "no build args that could carry secrets"


def test_deterministic_browser_providers_are_absent_from_production_configuration() -> None:
    production = "\n".join(
        [
            (ROOT / "compose.yaml").read_text(encoding="utf-8"),
            DOCKERFILE_API,
            DOCKERFILE_WEB,
        ]
    )

    assert "e2e_fake_app" not in production
    assert "deterministic-browser-test" not in production
    assert "compose.e2e.yaml" not in production
    assert "compose.e2e-investigation.yaml" not in production
    assert "investigation_app" not in production


def test_the_api_image_copies_no_test_code() -> None:
    copied = [line.split()[1] for line in DOCKERFILE_API.splitlines() if line.startswith("COPY ")]
    assert not [path for path in copied if path.startswith("tests")]


def test_the_investigation_overlay_mounts_tests_read_only_and_selects_scripted_adapters() -> None:
    overlay = yaml.safe_load((ROOT / "compose.e2e-investigation.yaml").read_text(encoding="utf-8"))
    api = overlay["services"]["api"]
    assert api["volumes"] == ["./tests:/app/tests:ro", "./sample_data:/app/sample_data:ro"]
    assert "tests.e2e.investigation_app:build_scripted_app" in api["command"]
    assert set(overlay["services"]) == {"api"}


@pytest.mark.parametrize(
    "module", ["tests.e2e.investigation_app", "tests.e2e.compose_investigation_smoke"]
)
def test_the_overlay_modules_import_with_only_what_the_container_has(
    module: str, tmp_path: Path
) -> None:
    """The API image has no pytest, and the overlay mounts only ``tests`` and ``sample_data``."""
    assert not re.search(r"^pytest", (ROOT / "requirements.txt").read_text("utf-8"), re.MULTILINE)
    overlay = yaml.safe_load((ROOT / "compose.e2e-investigation.yaml").read_text(encoding="utf-8"))
    mounted = [v.split(":")[0].removeprefix("./") for v in overlay["services"]["api"]["volumes"]]
    ignored = shutil.ignore_patterns("__pycache__", "node_modules", "web")
    for name in ("apps", "config", "packages", "scripts", "src", *mounted):
        shutil.copytree(ROOT / name, tmp_path / name, ignore=ignored)
    code = (
        "import sys; sys.path.insert(0, sys.argv[1])\n"
        "sys.modules['pytest'] = sys.modules['_pytest'] = None\n"
        f"import {module}\n"
        f"assert sys.modules[{module!r}].__file__.startswith(sys.argv[1])\n"
    )
    result = subprocess.run(
        [sys.executable, "-P", "-c", code, str(tmp_path)],
        cwd=tmp_path,
        env={k: v for k, v in os.environ.items() if k != "PYTHONPATH"},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr[-2000:]


def test_api_state_lives_in_named_volumes_and_orphans_are_swept() -> None:
    api = SERVICES["api"]

    assert set(api["volumes"]) == {"bi-data:/data", "bi-audit:/audit", "bi-models:/models"}
    assert set(COMPOSE["volumes"]) == {"bi-data", "bi-audit", "bi-models"}
    assert api["environment"]["SWEEP_ORPHANED_WORKSPACES"] == "true"
    assert api["stop_grace_period"] == "30s"


def test_web_waits_for_a_healthy_api_and_images_use_local_tags() -> None:
    assert SERVICES["web"]["depends_on"]["api"]["condition"] == "service_healthy"
    for service in SERVICES.values():
        assert service["image"].endswith(":local")
        assert "latest" not in service["image"]


def test_streamlit_profile_has_its_own_image_and_healthcheck() -> None:
    streamlit = SERVICES["streamlit"]

    # The optional developer-only UI never shares the production API image (its lock is
    # separate and not audited by CI).
    assert streamlit["build"]["dockerfile"] == "Dockerfile.streamlit"
    assert streamlit["image"] != SERVICES["api"]["image"]
    assert SERVICES["api"]["build"]["dockerfile"] == "Dockerfile.api"
    assert streamlit["healthcheck"]["test"][0] == "CMD"
    assert "_stcore/health" in " ".join(streamlit["healthcheck"]["test"])


def test_compose_environment_only_uses_variables_the_application_reads() -> None:
    settings_source = (ROOT / "config" / "settings.py").read_text(encoding="utf-8")
    read_by_settings = set(re.findall(r'"([A-Z][A-Z0-9_]+)"', settings_source))
    third_party = {"HF_HUB_OFFLINE"}
    for name, service in SERVICES.items():
        for variable in service.get("environment", {}):
            assert variable in read_by_settings | third_party, f"{name}: unknown {variable}"


def test_every_interpolated_compose_variable_is_documented_in_env_example() -> None:
    documented = set(
        re.findall(
            r"^#?\s*([A-Z][A-Z0-9_]+)=",
            (ROOT / ".env.example").read_text(encoding="utf-8"),
            re.MULTILINE,
        )
    )
    interpolated = set(
        re.findall(r"\$\{([A-Z][A-Z0-9_]+)", (ROOT / "compose.yaml").read_text(encoding="utf-8"))
    )

    assert interpolated <= documented, sorted(interpolated - documented)


# --- Dockerfiles -----------------------------------------------------------------------------


@pytest.mark.parametrize("dockerfile", DOCKERFILES, ids=DOCKERFILE_IDS)
def test_dockerfiles_are_multi_stage_with_digest_pinned_bases(dockerfile: str) -> None:
    # Literal digest-pinned FROM lines (not ARG defaults) so Dependabot's docker ecosystem can
    # propose digest updates; later stages may only derive from an earlier named stage.
    stages = _stages(dockerfile)
    assert len(stages) >= 2
    known_stages: set[str] = set()
    pinned = 0
    for line in stages:
        match = re.match(r"FROM (\S+)(?: AS (\S+))?$", line)
        assert match, line
        image, name = match.groups()
        if image in known_stages:
            pass
        else:
            assert re.search(r"@sha256:[0-9a-f]{64}$", image), f"unpinned base image: {line}"
            assert ":latest" not in image
            pinned += 1
        if name:
            known_stages.add(name)
    assert pinned >= 1, "at least one digest-pinned base image is required"
    assert not [line for line in _instructions(dockerfile, "ARG") if "_IMAGE=" in line]


@pytest.mark.parametrize("dockerfile", DOCKERFILES, ids=DOCKERFILE_IDS)
def test_dockerfiles_bake_no_secrets_and_declare_a_healthcheck(dockerfile: str) -> None:
    assert _instructions(dockerfile, "HEALTHCHECK")
    for instruction in ("ARG", "ENV"):
        for line in _instructions(dockerfile, instruction):
            names = re.findall(r"(?:^|\s)([A-Z_]+)=", line.split(" ", 1)[1] + " ")
            assert not any(SECRET_NAME.search(name) for name in names), line
    assert not re.search(r"COPY\s+[^\n]*\.env(\s|$)", dockerfile)
    assert "secrets.toml" not in dockerfile


def test_api_image_runs_as_a_fixed_non_root_user_with_a_read_only_friendly_layout() -> None:
    users = _instructions(DOCKERFILE_API, "USER")

    assert users == ["USER 10001:10001"]
    assert "--uid 10001" in DOCKERFILE_API
    for path in ("/data", "/audit", "/models"):
        assert path in DOCKERFILE_API
    assert "HOME=/tmp" in DOCKERFILE_API
    cmd = _instructions(DOCKERFILE_API, "CMD")[0]
    assert cmd.startswith('CMD ["uvicorn"'), "exec form so signals reach the server"
    assert '"--factory", "apps.api.runtime:create_runtime_app"' in cmd
    assert "apps.api.main:app" not in DOCKERFILE_API
    assert "--timeout-graceful-shutdown" in cmd


def test_api_dependencies_install_reproducibly_from_the_lock_file() -> None:
    assert "-c requirements.lock" in DOCKERFILE_API
    assert "download.pytorch.org/whl/cpu" in DOCKERFILE_API
    assert "pip install --upgrade" not in DOCKERFILE_API
    assert "requirements-dev" not in DOCKERFILE_API


@pytest.mark.parametrize(
    "dockerfile", [DOCKERFILE_API, DOCKERFILE_STREAMLIT], ids=["api", "streamlit"]
)
def test_python_images_pin_the_patched_debian_packages(dockerfile: str) -> None:
    assert "apt=2.6.2" in dockerfile
    assert "libapt-pkg6.0=2.6.2" in dockerfile
    assert "apt-get upgrade" not in dockerfile
    assert "dist-upgrade" not in dockerfile
    assert "libssl3=3.0.22-1~deb12u2" in dockerfile
    assert "openssl=3.0.22-1~deb12u2" in dockerfile
    # CVE-2025-6020 (DLA-4941-1), CVE-2026-124851 (DLA-4946-1), CVE-2026-85091 (DLA-4951-1).
    for package in ("libpam-modules", "libpam-modules-bin", "libpam-runtime", "libpam0g"):
        assert f"{package}=1.5.2-6+deb12u3" in dockerfile
    assert "libzstd1=1.5.4+dfsg2-5+deb12u1" in dockerfile
    assert "zlib1g=1:1.2.13.dfsg-1+deb12u1" in dockerfile
    # CVE-2026-53613 (util-linux): every installed binary package of the source, one version.
    assert "bsdutils=1:2.38.1-5+deb12u4" in dockerfile
    for package in (
        "libblkid1",
        "libmount1",
        "libsmartcols1",
        "libuuid1",
        "mount",
        "util-linux",
        "util-linux-extra",
    ):
        assert f"{package}=2.38.1-5+deb12u4" in dockerfile
    # CVE-2026-136270 (glibc): libc6 and libc-bin move together.
    for package in ("libc6", "libc-bin"):
        assert f"{package}=2.36-9+deb12u15" in dockerfile
    # CVE-2026-150246 (shadow, DSA-6714-1): login and passwd move together.
    for package in ("login", "passwd"):
        assert f"{package}=1:4.13.1+dfsg1-0+deb12u1" in dockerfile
    assert "apt-get install --no-install-recommends --yes" in dockerfile
    assert "rm -rf /var/lib/apt/lists/*" in dockerfile


def _pins(name: str) -> dict[str, str]:
    lines = (ROOT / name).read_text(encoding="utf-8").splitlines()
    pins = [line.split(";")[0].strip() for line in lines if "==" in line]
    return {pin.split("==")[0].lower(): pin.split("==")[1] for pin in pins}


def test_streamlit_never_reaches_the_production_environment_or_image() -> None:
    production = _pins("requirements.lock")
    assert "streamlit" not in production
    assert "streamlit" not in _pins("requirements.txt")
    assert int(production["pillow"].split(".")[0]) >= 13  # patched; Streamlit caps it below 13
    steps = " ".join(_instructions(DOCKERFILE_API, "COPY") + _instructions(DOCKERFILE_API, "RUN"))
    assert "requirements-streamlit" not in steps
    assert "app.py" not in steps and ".streamlit" not in steps
    assert "import streamlit" not in steps and "STREAMLIT_" not in DOCKERFILE_API
    assert "find_spec('streamlit') is not None" in DOCKERFILE_API  # the build fails if it appears


def test_the_streamlit_image_installs_only_its_isolated_lock() -> None:
    developer = _pins("requirements-streamlit.lock")
    assert "streamlit" in developer
    assert "-c requirements-streamlit.lock" in DOCKERFILE_STREAMLIT
    assert "-c requirements.lock" not in DOCKERFILE_STREAMLIT
    assert _instructions(DOCKERFILE_STREAMLIT, "USER") == ["USER 10001:10001"]
    assert _instructions(DOCKERFILE_STREAMLIT, "CMD")[0].startswith('CMD ["streamlit", "run"')


def test_web_image_uses_reproducible_installs_and_an_unprivileged_server() -> None:
    assert "npm ci" in DOCKERFILE_WEB and "npm install" not in DOCKERFILE_WEB
    assert "nginx-unprivileged" in DOCKERFILE_WEB
    # Root is allowed for exactly one step, the pinned apk upgrade, and the image then returns
    # to the base image's unprivileged nginx user, which is the user it runs as.
    runtime = DOCKERFILE_WEB.split(" AS runtime", 1)[1]
    assert _instructions(runtime, "USER") == ["USER root", "USER 101"]
    elevated = runtime.split("USER root", 1)[1].split("USER 101", 1)[0].replace("\\\n", " ")
    elevated_steps = [" ".join(line.split()) for line in elevated.splitlines()]
    elevated_steps = [step for step in elevated_steps if step and not step.startswith("#")]
    assert len(elevated_steps) == 1
    assert elevated_steps[0].startswith("RUN apk add --no-cache ")
    assert _instructions(runtime, "RUN") == elevated_steps  # nothing else runs in the runtime
    assert "EXPOSE 8080" in DOCKERFILE_WEB


# Alpine 3.24 fixed CVE-2026-140044 in busybox 1.37.0-r32. A repin may move up, never below it.
BUSYBOX_CVE_2026_140044_FIXED = (1, 37, 0, 32)


def _alpine_version(version: str) -> tuple[int, ...]:
    match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)-r(\d+)", version)
    assert match is not None, version
    return tuple(int(part) for part in match.groups())


def test_web_image_upgrades_every_busybox_package_to_the_patched_release() -> None:
    # CVE-2026-140044: busybox, busybox-binsh and ssl_client are built from one source package,
    # so they move together in a single exact-pinned apk transaction.
    install = _instructions(DOCKERFILE_WEB, "RUN apk")
    assert install == [
        "RUN apk add --no-cache busybox=1.37.0-r35 busybox-binsh=1.37.0-r35 ssl_client=1.37.0-r35"
    ]
    assert "apk upgrade" not in DOCKERFILE_WEB
    pins = dict(re.findall(r"\b(busybox|busybox-binsh|ssl_client)=(\S+)", install[0]))
    assert set(pins) == {"busybox", "busybox-binsh", "ssl_client"}
    assert len(set(pins.values())) == 1, "one source package, one release"
    for version in pins.values():
        assert _alpine_version(version) >= BUSYBOX_CVE_2026_140044_FIXED


def test_toolchain_versions_match_the_repository_declarations() -> None:
    node_version = (ROOT / ".nvmrc").read_text(encoding="utf-8").strip()
    requires = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"][
        "requires-python"
    ]
    python_tag = re.search(r"python:(\d+\.\d+)", DOCKERFILE_API)
    assert python_tag is not None
    minor = tuple(int(part) for part in python_tag.group(1).split("."))

    assert f"node:{node_version}-" in DOCKERFILE_WEB
    assert (3, 12) <= minor < (3, 15) and requires == ">=3.12,<3.15"


# --- ignore rules and attributes ------------------------------------------------------------------


def test_docker_ignore_keeps_secrets_state_and_dependencies_out_of_the_context() -> None:
    lines = {
        line.strip()
        for line in (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    }

    for required in (".env", ".env.*", "data/", ".git/", ".venv/", "**/node_modules/", "backups/"):
        assert required in lines, required
    assert "!.env.example" in lines
    assert ".streamlit/secrets.toml" in lines


def test_line_endings_are_pinned_for_files_executed_in_linux_containers() -> None:
    attributes = (ROOT / ".gitattributes").read_text(encoding="utf-8")

    for pattern in ("*.sh text eol=lf", "Dockerfile* text eol=lf", "compose.yaml text eol=lf"):
        assert pattern in attributes
    for script in (ROOT / "ops").glob("*.sh"):
        content = script.read_bytes()
        assert b"\r\n" not in content, f"{script.name} must use LF endings"
        assert b"set -eu" in content


# --- nginx --------------------------------------------------------------------------------------


def test_nginx_proxies_only_the_api_and_health_paths() -> None:
    locations = re.findall(r"location\s+(?:=\s+)?(\S+)\s*\{", NGINX)
    proxied = re.findall(r"location\s+(\S+)\s*\{[^}]*proxy_pass", NGINX, re.DOTALL)

    assert set(locations) == {"/nginx-health", "/api/", "/health/", "/"}
    assert set(proxied) == {"/api/", "/health/"}, "API docs and OpenAPI must not be proxied"
    assert "try_files $uri /index.html" in NGINX


def test_nginx_sends_security_headers_and_does_not_break_their_inheritance() -> None:
    for header in (
        "X-Content-Type-Options",
        "X-Frame-Options",
        "Referrer-Policy",
        "Content-Security-Policy",
        "Permissions-Policy",
    ):
        assert f'add_header {header} "' in NGINX
    csp = re.search(r'add_header Content-Security-Policy "([^"]+)"', NGINX)
    assert csp is not None
    for directive in ("default-src 'self'", "frame-ancestors 'none'", "object-src 'none'"):
        assert directive in csp.group(1)
    assert "'unsafe-eval'" not in csp.group(1) and "script-src 'self';" in csp.group(1)
    assert "server_tokens off;" in NGINX
    # add_header inside a location would silently drop every inherited security header.
    _, locations = re.split(r"\n\s*location\s", NGINX, maxsplit=1)
    assert "add_header" not in locations


def test_nginx_body_limit_covers_the_largest_permitted_upload() -> None:
    limit = re.search(r"client_max_body_size\s+(\d+)m;", NGINX)
    assert limit is not None
    defaults = Settings(
        app_data_dir=Path("."),
        sqlite_db_path=Path("."),
        gemini_api_key=None,
        gemini_model="model",
        embedding_model="embedding",
    )
    largest_upload_mb = max(defaults.max_tabular_upload_bytes, defaults.max_total_pdf_bytes) / (
        1024 * 1024
    )

    assert int(limit.group(1)) > largest_upload_mb


def test_nginx_resolves_the_api_at_request_time_so_upgrades_do_not_strand_the_proxy() -> None:
    assert "resolver 127.0.0.11" in NGINX
    assert "set $api_upstream http://api:8000;" in NGINX
    assert "proxy_pass http://api:8000" not in NGINX


def test_access_logs_never_record_query_strings_that_carry_the_oidc_code() -> None:
    log_format = NGINX.split("log_format path_only", 1)[1].split("server {", 1)[0]

    assert "--no-access-log" in DOCKERFILE_API
    assert "$uri" in log_format
    assert "$request " not in log_format and "$request_uri" not in log_format
    assert "$args" not in log_format and "$query_string" not in log_format
    assert "access_log /var/log/nginx/access.log path_only;" in NGINX
