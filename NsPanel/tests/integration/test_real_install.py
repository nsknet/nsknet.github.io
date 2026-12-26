"""Real installs on a throwaway Ubuntu machine (the GitHub runner in CI).

These run the exact command the panel would run (core.bash_invoker.build_cmd)
as root, then check the result from the outside. They change the machine, so
they only run when NSPANEL_INTEGRATION=1 on Linux as root:

    sudo -E env "PATH=$PATH" NSPANEL_INTEGRATION=1 python -m pytest tests/integration -v
"""

import os
import re
import shutil
import subprocess
import sys

import pytest

from config import SCRIPTS_DIR
from core import bash_invoker

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("NSPANEL_INTEGRATION") != "1"
        or not sys.platform.startswith("linux")
        or not hasattr(os, "geteuid")
        or os.geteuid() != 0,
        reason="needs NSPANEL_INTEGRATION=1, Linux and root",
    ),
]

PANEL_PORT = "7777"
# What a panel install dialog would send along with every database install.
DB_ENV = {"DB_PASSWORD": "ci-only-Db-pass-1", "ALLOWED_SUBNETS": "10.0.0.0/8"}


def run_action_raw(
    function: str, *args: str, script: str, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """Run one bash action the way the job runner does."""
    cmd = bash_invoker.build_cmd(function, *args, script=script)
    return subprocess.run(
        cmd,
        env={**os.environ, "DEBIAN_FRONTEND": "noninteractive", **(env or {})},
        capture_output=True,
        text=True,
        timeout=1200,
    )


def run_action(function: str, *args: str, script: str, env: dict[str, str] | None = None) -> str:
    """Run one bash action; fail with its output."""
    result = run_action_raw(function, *args, script=script, env=env)
    output = result.stdout + result.stderr
    assert result.returncode == 0, f"{function} exited {result.returncode}\n{output[-6000:]}"
    return output


def sh(*cmd: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, env={**os.environ, **(env or {})}, capture_output=True, text=True, timeout=60)


def script_default(script: str, variable: str) -> str:
    """The version a first install gets: `VARIABLE="value"` in scripts/<script>."""
    text = (SCRIPTS_DIR / script).read_text(encoding="utf-8")
    match = re.search(rf'^{variable}="([^"]*)"', text, re.MULTILINE)
    assert match, f"{script} does not set {variable}"
    return match.group(1)


def installed(pattern: str) -> dict[str, str]:
    """Fully installed packages matching a dpkg glob, name -> version."""
    out = sh("dpkg-query", "-W", "-f=${db:Status-Abbrev} ${Package} ${Version}\n", pattern).stdout
    found = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 3 and parts[0] == "ii":
            found[parts[1]] = parts[2]
    return found


def versions_of(pattern: str, name_regex: str) -> list[str]:
    """The captured group of every installed package name matching `name_regex`."""
    return sorted(m.group(1) for name in installed(pattern) if (m := re.fullmatch(name_regex, name)))


def http_status(url: str, user: str | None = None) -> str:
    cmd = ["curl", "-s", "-o", "/dev/null", "-w", "%{http_code}", "--max-time", "10"]
    if user:
        cmd += ["-u", user]
    return sh(*cmd, url).stdout.strip()


def test_nginx_installs_and_serves():
    run_action("install_nginx", script="nginx.sh")
    assert sh("systemctl", "is-active", "nginx").stdout.strip() == "active"
    assert sh("nginx", "-t").returncode == 0
    assert os.path.isdir("/var/www/nginx/sites")


def test_redis_installs_with_a_password_and_uninstalls():
    password = "ci-only-Redis-pass-1"
    run_action(
        "install_redis",
        script="redis.sh",
        env={"DB_PASSWORD": password, "ALLOWED_SUBNETS": "10.0.0.0/8"},
    )
    assert sh("systemctl", "is-active", "redis-server").stdout.strip() == "active"

    anonymous = sh("redis-cli", "ping")
    assert "PONG" not in anonymous.stdout, "Redis answered without a password"
    authed = subprocess.run(
        ["redis-cli", "ping"],
        env={**os.environ, "REDISCLI_AUTH": password},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert authed.stdout.strip() == "PONG"
    assert oct(os.stat("/etc/redis/credentials.yml").st_mode & 0o777) == "0o600"

    run_action("uninstall_redis", script="redis.sh")
    assert sh("systemctl", "is-active", "redis-server").stdout.strip() != "active"


# The tests below install a tool twice: first an older version by name (a host
# set up before the default moved), where Re-install and Uninstall without a
# version must stay on that version, then the default a first install gets.


def pg_majors() -> list[str]:
    return versions_of("postgresql-[0-9]*", r"postgresql-(\d+)")


def psql(password: str) -> subprocess.CompletedProcess[str]:
    return sh(
        "psql", "-h", "127.0.0.1", "-U", "postgres", "-d", "postgres", "-Atc", "show server_version",
        env={"PGPASSWORD": password},
    )  # fmt: skip


def test_postgres_keeps_an_installed_major_and_defaults_to_the_new_one():
    default = script_default("postgres.sh", "PG_DEFAULT_VERSION")
    password = DB_ENV["DB_PASSWORD"]

    # Runner images ship a PostgreSQL of their own: uninstall acts on whatever is there.
    for _ in range(3):
        if not pg_majors():
            break
        run_action("uninstall_postgres", script="postgres.sh")
    assert pg_majors() == []

    run_action("install_postgres", script="postgres.sh", env={**DB_ENV, "POSTGRES_VERSION": "16"})
    assert pg_majors() == ["16"]
    run_action("install_postgres", script="postgres.sh", env=DB_ENV)  # Re-install
    assert pg_majors() == ["16"], "a re-install switched majors"
    assert psql(password).stdout.startswith("16.")
    run_action("uninstall_postgres", script="postgres.sh")
    assert pg_majors() == []
    assert not os.path.exists("/var/lib/postgresql/16"), "uninstall left the data directory"

    run_action("install_postgres", script="postgres.sh", env=DB_ENV)
    assert pg_majors() == [default]
    assert sh("systemctl", "is-active", "postgresql").stdout.strip() == "active"
    assert psql(password).stdout.startswith(f"{default}.")
    assert psql("not-the-password").returncode != 0
    assert oct(os.stat("/etc/postgresql/credentials.yml").st_mode & 0o777) == "0o600"

    run_action("uninstall_postgres", script="postgres.sh")
    assert pg_majors() == []


def php_fpm_versions() -> list[str]:
    return versions_of("php*-fpm", r"php(\d+\.\d+)-fpm")


def test_php_keeps_an_installed_version_and_defaults_to_the_new_one():
    default = script_default("php.sh", "PHP_DEFAULT_VERSION")

    # Runner images ship PHP too.
    for _ in range(4):
        if not php_fpm_versions():
            break
        run_action("uninstall_php", script="php.sh")
    assert php_fpm_versions() == []

    run_action("install_php", script="php.sh", env={"PHP_VERSION": "8.3"})
    assert php_fpm_versions() == ["8.3"]
    run_action("install_php", script="php.sh")  # Re-install
    assert php_fpm_versions() == ["8.3"], "a re-install added another PHP version"
    run_action("uninstall_php", script="php.sh")
    assert php_fpm_versions() == [], "uninstall missed the installed version"

    run_action("install_php", script="php.sh")
    assert php_fpm_versions() == [default]
    assert sh("systemctl", "is-active", f"php{default}-fpm").stdout.strip() == "active"
    assert os.path.exists(f"/run/php/php{default}-fpm.sock")
    assert sh(f"php{default}", "-r", "echo PHP_MAJOR_VERSION.'.'.PHP_MINOR_VERSION;").stdout == default

    run_action("uninstall_php", script="php.sh")
    assert php_fpm_versions() == []


def mongo_version() -> str:
    return installed("mongodb-org-server").get("mongodb-org-server", "")


def mongo_ping(uri: str) -> subprocess.CompletedProcess[str]:
    return sh("mongosh", "--quiet", "--norc", uri, "--eval", "db.adminCommand({ listDatabases: 1 }).ok")


def test_mongodb_keeps_an_installed_branch_and_defaults_to_the_new_one():
    default = script_default("mongodb.sh", "MONGO_DEFAULT_VERSION")
    password = DB_ENV["DB_PASSWORD"]

    run_action("install_mongodb", script="mongodb.sh", env={**DB_ENV, "MONGODB_VERSION": "8.3"})
    assert mongo_version().startswith("8.3.")
    run_action("install_mongodb", script="mongodb.sh", env=DB_ENV)  # Re-install
    assert mongo_version().startswith("8.3."), "a re-install upgraded the server"
    run_action("uninstall_mongodb", script="mongodb.sh")
    assert mongo_version() == ""

    run_action("install_mongodb", script="mongodb.sh", env=DB_ENV)
    assert mongo_version().startswith(f"{default}.")
    assert sh("systemctl", "is-active", "mongod").stdout.strip() == "active"
    authed = mongo_ping(f"mongodb://admin:{password}@127.0.0.1:27017/admin")
    assert authed.stdout.strip() == "1", authed.stdout + authed.stderr
    anonymous = mongo_ping("mongodb://127.0.0.1:27017/admin")
    assert anonymous.stdout.strip() != "1", "MongoDB listed databases without a login"
    assert oct(os.stat("/etc/mongodb/credentials.yml").st_mode & 0o777) == "0o600"

    run_action("uninstall_mongodb", script="mongodb.sh")
    assert mongo_version() == ""


def elastic_version(package: str) -> str:
    return installed(package).get(package, "")


def test_elasticsearch_and_kibana_stay_on_one_major():
    default = script_default("elasticsearch.sh", "ELASTIC_DEFAULT_MAJOR")
    password = DB_ENV["DB_PASSWORD"]
    env = {**DB_ENV, "ES_HEAP": "1g"}

    # A host on the previous major: Kibana installed later must match the node.
    run_action("install_elasticsearch", script="elasticsearch.sh", env={**env, "ELASTIC_MAJOR": "8"})
    assert elastic_version("elasticsearch").startswith("8.")
    run_action("install_kibana", script="elasticsearch.sh", env=env)
    assert elastic_version("kibana").startswith("8."), "Kibana of another major than the node"
    run_action("uninstall_kibana", script="elasticsearch.sh")
    run_action("uninstall_elasticsearch", script="elasticsearch.sh")
    assert elastic_version("elasticsearch") == "" and elastic_version("kibana") == ""

    run_action("install_elasticsearch", script="elasticsearch.sh", env=env)
    assert elastic_version("elasticsearch").startswith(f"{default}.")
    assert sh("systemctl", "is-active", "elasticsearch").stdout.strip() == "active"
    assert http_status("http://127.0.0.1:9200/", f"elastic:{password}") == "200"
    assert http_status("http://127.0.0.1:9200/") == "401"
    assert oct(os.stat("/etc/elasticsearch/credentials.yml").st_mode & 0o777) == "0o600"

    run_action("uninstall_elasticsearch", script="elasticsearch.sh")
    assert elastic_version("elasticsearch") == ""


OPENOBSERVE_CRED = "/opt/openobserve/credentials.yml"


def openobserve_cred(key: str) -> str:
    with open(OPENOBSERVE_CRED, encoding="utf-8") as fh:
        match = re.search(rf'^{key}: "(.*)"$', fh.read(), re.MULTILINE)
    assert match, f"{OPENOBSERVE_CRED} has no {key}"
    return match.group(1)


def openobserve_up() -> bool:
    return http_status("http://127.0.0.1:5080/healthz") == "200"


def test_openobserve_keeps_an_installed_release_and_defaults_to_the_new_one():
    default = script_default("openobserve.sh", "OPENOBSERVE_DEFAULT_VERSION")
    env = {"ALLOWED_SUBNETS": "10.0.0.0/8"}  # no DB_PASSWORD: the script generates one

    run_action("install_openobserve", script="openobserve.sh", env={**env, "OPENOBSERVE_VERSION": "0.80.3"})
    assert openobserve_cred("version") == "0.80.3"
    run_action("install_openobserve", script="openobserve.sh", env=env)  # Re-install
    assert openobserve_cred("version") == "0.80.3", "a re-install jumped releases"
    run_action("uninstall_openobserve", script="openobserve.sh")
    assert not os.path.exists("/opt/openobserve")

    # 1.x rejects a password without a symbol; the install must say so up front
    # instead of leaving a service that restarts forever.
    weak_env = {**env, "DB_PASSWORD": "OnlyLetters123"}
    weak = run_action_raw("install_openobserve", script="openobserve.sh", env=weak_env)
    assert weak.returncode != 0 and "needs a root password" in weak.stdout
    assert not os.path.exists("/opt/openobserve/openobserve")

    run_action("install_openobserve", script="openobserve.sh", env=env)
    assert openobserve_cred("version") == default
    assert openobserve_up(), "the install returned before OpenObserve answered on :5080"
    login = f"{openobserve_cred('admin_email')}:{openobserve_cred('admin_password')}"
    api = "http://127.0.0.1:5080/api/default/streams"
    assert http_status(api, login) == "200"
    assert http_status(api, "admin@localhost.local:not-the-password") == "401"
    assert oct(os.stat(OPENOBSERVE_CRED).st_mode & 0o777) == "0o600"

    run_action("uninstall_openobserve", script="openobserve.sh")
    assert not os.path.exists("/opt/openobserve")


@pytest.mark.skipif(shutil.which("sshd") is None, reason="no OpenSSH server on this machine")
def test_enabling_ufw_keeps_ssh_and_the_panel_reachable():
    ssh_ports = {
        line.split()[1] for line in sh("sshd", "-T").stdout.splitlines() if line.startswith("port ")
    } or {"22"}

    run_action("install_ufw", script="firewall.sh", env={"NSPANEL_PORT": PANEL_PORT})
    status = sh("ufw", "status").stdout
    assert "Status: active" in status
    rules = [line.split()[0] for line in status.splitlines() if "ALLOW" in line]
    for port in ssh_ports:
        assert any(rule.split("/")[0] == port or rule == "OpenSSH" for rule in rules), status
    assert any(rule.split("/")[0] == PANEL_PORT for rule in rules), status
