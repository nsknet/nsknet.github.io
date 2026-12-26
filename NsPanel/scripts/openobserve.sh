#!/usr/bin/env bash
# openobserve.sh — OpenObserve on Ubuntu 22.04 / 24.04 (amd64, arm64)
# Docs: https://openobserve.ai/docs/quickstart/
#
# Root credentials live in /etc/openobserve/env (0600, EnvironmentFile), never
# in the unit. There is no change-password action: OpenObserve only reads them
# to create the root user on first start; change the password in its UI.

# Fail fast: abort on the first error and on failures anywhere in a pipeline.
# (-u is intentionally omitted: some functions reference optional env vars such
#  as ALLOWED_SUBNETS that may legitimately be unset.)
set -eo pipefail


OPENOBSERVE_DIR="/opt/openobserve"
OPENOBSERVE_DATA="/var/lib/openobserve"
OPENOBSERVE_SERVICE="/var/www/services/openobserve.service"
OPENOBSERVE_CRED_FILE="${OPENOBSERVE_DIR}/credentials.yml"
# Release a first install gets; OPENOBSERVE_VERSION overrides it
# (see https://openobserve.ai/downloads/).
OPENOBSERVE_DEFAULT_VERSION="1.3.0"

# The release a previous install recorded, while its binary is still in place
# ("" if none).
_openobserve_installed_version() {
    if [ -x "${OPENOBSERVE_DIR}/openobserve" ] && [ -f "$OPENOBSERVE_CRED_FILE" ]; then
        sed -n 's/^version: "\(.*\)"$/\1/p' "$OPENOBSERVE_CRED_FILE" | head -n1
    fi
}

# The root password rule OpenObserve enforces from 1.0 on.
_openobserve_password_ok() {
    local pw="$1"
    [ "${#pw}" -ge 8 ] && [ "${#pw}" -le 128 ] \
        && [[ "$pw" =~ [[:lower:]] ]] && [[ "$pw" =~ [[:upper:]] ]] \
        && [[ "$pw" =~ [[:digit:]] ]] && [[ "$pw" =~ [^[:alnum:]] ]]
}

# Wait until the HTTP port answers. A failed start (a rejected root password, a
# data directory from a newer release) shows only after `systemctl restart` returned.
_openobserve_wait_ready() {
    local i code
    for ((i = 0; i < 45; i++)); do
        code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 http://127.0.0.1:5080/healthz || true)"
        if [ "$code" = "200" ]; then
            return 0
        fi
        sleep 2
    done
    echo "❌  OpenObserve did not answer on 127.0.0.1:5080 in time. Recent log:"
    journalctl -u openobserve --no-pager -n 30 || true
    return 1
}

install_openobserve() {
    echo "════════════════════════════════════════════════════════════"
    echo "  Installing OpenObserve"
    echo "════════════════════════════════════════════════════════════"

    # Static release binaries: amd64 (musl) and arm64.
    _require_platform "OpenObserve" "22.04 24.04" "amd64 arm64"

    # OPENOBSERVE_VERSION wins. Without it, a host that already runs OpenObserve
    # keeps its release — a Re-install must not jump releases under existing
    # data — and a first install gets OPENOBSERVE_DEFAULT_VERSION.
    local version="${OPENOBSERVE_VERSION:-}"
    if [ -z "$version" ]; then
        version="$(_openobserve_installed_version)"
        version="${version:-$OPENOBSERVE_DEFAULT_VERSION}"
    fi
    version="${version#v}"
    if [[ ! "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+([.-][0-9A-Za-z.]+)?$ ]]; then
        echo "❌  OPENOBSERVE_VERSION must look like 1.3.0 (got '${version}')."
        return 1
    fi

    # ── Credentials: use the password supplied by the panel, else generate ──
    # (gen_password is hex only; the suffix adds the classes OpenObserve 1.x needs.)
    local admin_email="admin@localhost.local"
    local admin_pass
    admin_pass="${DB_PASSWORD:-$(gen_password)_Oo1}"

    # OpenObserve reads ZO_ROOT_USER_* only to create the root user on first
    # start. With existing data the stored password stays in force, so keep the
    # saved one rather than write a password into the files that does not work.
    if [ -n "$(ls -A "$OPENOBSERVE_DATA" 2>/dev/null)" ]; then
        local saved=""
        if [ -f "$OPENOBSERVE_CRED_FILE" ]; then
            saved="$(sed -n 's/^admin_password: "\(.*\)"$/\1/p' "$OPENOBSERVE_CRED_FILE")"
        fi
        if [ -n "$saved" ]; then
            if [ "$saved" != "$admin_pass" ]; then
                log_warn "Existing data in ${OPENOBSERVE_DATA}: the root password is unchanged (change it in the OpenObserve UI)."
            fi
            admin_pass="$saved"
        else
            log_warn "Existing data in ${OPENOBSERVE_DATA}: the new password only applies if no root user exists yet."
        fi
    fi

    # Checked before anything is downloaded: from 1.0 on the service refuses to
    # start with a password it finds too weak, seconds after systemd reports
    # the unit as started.
    if [ "${version%%.*}" -ge 1 ] && ! _openobserve_password_ok "$admin_pass"; then
        echo "❌  OpenObserve ${version} needs a root password of 8–128 characters with a lowercase"
        echo "    letter, an uppercase letter, a digit and a symbol (for example _ or -)."
        return 1
    fi

    local asset
    case "$(_os_arch)" in
        amd64) asset="openobserve-v${version}-linux-amd64-musl.tar.gz" ;;
        arm64) asset="openobserve-v${version}-linux-arm64.tar.gz" ;;
    esac

    apt-get update -q
    apt-get install -y curl tar

    # ── Download and verify ───────────────────────────────────────
    local url="https://downloads.openobserve.ai/releases/openobserve/v${version}/${asset}"
    local tmp
    tmp="$(mktemp -d)"
    echo "▶  Downloading ${url}..."
    if ! curl -fsSL --max-time 600 --retry 3 "$url" -o "${tmp}/${asset}"; then
        rm -rf "$tmp"
        echo "❌  Download failed: ${url}"
        return 1
    fi

    # Checksum: OPENOBSERVE_SHA256 pins one; otherwise use the .sha256sum the
    # vendor publishes next to each asset (tried under both common names). It
    # comes from the same server, so it guards against corruption and truncated
    # downloads, not against a compromised release. No checksum → no install.
    local expected="${OPENOBSERVE_SHA256:-}" sum_name
    if [ -z "$expected" ]; then
        for sum_name in "${asset}.sha256sum" "${asset}.sha256"; do
            expected="$(curl -fsSL --max-time 60 --retry 3 \
                "https://downloads.openobserve.ai/releases/openobserve/v${version}/${sum_name}" 2>/dev/null \
                | grep -oE '[0-9a-fA-F]{64}' | head -n1 || true)"
            [ -n "$expected" ] && break
        done
    fi
    if [ -z "$expected" ]; then
        rm -rf "$tmp"
        echo "❌  No published SHA-256 found for ${asset}."
        echo "    Set OPENOBSERVE_SHA256 to the checksum from the release page and retry."
        return 1
    fi
    _verify_sha256 "${tmp}/${asset}" "$expected" || { rm -rf "$tmp"; return 1; }

    mkdir -p "${tmp}/x"
    tar -xzf "${tmp}/${asset}" -C "${tmp}/x"
    if [ ! -f "${tmp}/x/openobserve" ]; then
        rm -rf "$tmp"
        echo "❌  ${asset} does not contain an 'openobserve' binary."
        return 1
    fi

    # ── Dedicated system user ─────────────────────────────────────
    if ! id openobserve &>/dev/null; then
        useradd --system --no-create-home --shell /usr/sbin/nologin openobserve
    fi

    # Root owns the binary (the service cannot rewrite it); swap it in with a
    # rename so a re-install never writes into a running executable.
    mkdir -p "$OPENOBSERVE_DIR" "$OPENOBSERVE_DATA" /var/www/services
    install -m 755 -o root -g root "${tmp}/x/openobserve" "${OPENOBSERVE_DIR}/openobserve.new"
    mv -f "${OPENOBSERVE_DIR}/openobserve.new" "${OPENOBSERVE_DIR}/openobserve"
    rm -rf "$tmp"
    chown openobserve:openobserve "$OPENOBSERVE_DIR"
    chown -R openobserve:openobserve "$OPENOBSERVE_DATA"

    # ── Root credentials ─────────────────────────────────────────
    # Kept in a root-only EnvironmentFile: Environment= lines in the unit are
    # world-readable (and visible via `systemctl show`).
    mkdir -p /etc/openobserve
    chmod 700 /etc/openobserve
    install -m 600 /dev/null /etc/openobserve/env
    printf 'ZO_ROOT_USER_EMAIL=%s\nZO_ROOT_USER_PASSWORD=%s\n' "$admin_email" "$admin_pass" \
        > /etc/openobserve/env

    # ── systemd service ───────────────────────────────────────────
    echo "▶  Writing systemd service..."
    cat > "$OPENOBSERVE_SERVICE" <<UNIT
[Unit]
Description=OpenObserve — observability platform
Documentation=https://openobserve.ai/docs/
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=openobserve
Group=openobserve
WorkingDirectory=${OPENOBSERVE_DIR}
ExecStart=${OPENOBSERVE_DIR}/openobserve

Restart=always
RestartSec=10
KillSignal=SIGTERM
TimeoutStopSec=30

# Listen on all interfaces; UFW restricts access to private subnets only.
Environment=ZO_HTTP_ADDR=0.0.0.0
Environment=ZO_HTTP_PORT=5080
Environment=ZO_DATA_DIR=${OPENOBSERVE_DATA}

EnvironmentFile=/etc/openobserve/env

# Production-grade settings
Environment=ZO_TELEMETRY=false
Environment=RUST_LOG=warn

[Install]
WantedBy=multi-user.target
UNIT

    systemctl daemon-reload
    systemctl enable "$OPENOBSERVE_SERVICE"
    # restart, not start: a re-install must pick up the new binary and env file.
    systemctl restart openobserve

    echo "▶  Waiting for OpenObserve to answer..."
    _openobserve_wait_ready
    systemctl status openobserve --no-pager || true

    # ── Save credentials ──────────────────────────────────────────
    echo "▶  Saving credentials to ${OPENOBSERVE_CRED_FILE}..."
    # Create it 0600 first: a later chmod leaves a window where the file is world-readable.
    install -m 600 /dev/null "$OPENOBSERVE_CRED_FILE"
    cat > "$OPENOBSERVE_CRED_FILE" <<CRED
# OpenObserve credentials
# Generated: $(date -u +"%Y-%m-%dT%H:%M:%SZ")
service: openobserve
version: "${version}"

admin_email: "${admin_email}"
admin_password: "${admin_pass}"

http_port: 5080
ui_url: "http://<server-ip>:5080"

data_dir: "${OPENOBSERVE_DATA}"
install_dir: "${OPENOBSERVE_DIR}"

notes: "Bound to 0.0.0.0; UFW restricts access to private subnets only."
CRED
    chmod 600 "$OPENOBSERVE_CRED_FILE"

    # ── Firewall: allow only private subnets, deny everything else ───────────
    _ufw_allow_port 5080 "OpenObserve"

    echo ""
    echo "════════════════════════════════════════════════════════════"
    echo "✔  OpenObserve ${version} installed."
    echo "   UI       : http://<server-ip>:5080"
    echo "   Allow    : ${ALLOWED_SUBNETS[*]}"
    echo "   Email    : ${admin_email}"
    echo "   Password : saved in ${OPENOBSERVE_CRED_FILE} (mode 600)"
    echo ""
    echo "   Credentials saved to: ${OPENOBSERVE_CRED_FILE}"
    echo "   Data dir  : ${OPENOBSERVE_DATA}"
    echo "════════════════════════════════════════════════════════════"
}

uninstall_openobserve() {
    echo "════════════════════════════════════════════════════════════"
    echo "  Removing OpenObserve"
    echo "════════════════════════════════════════════════════════════"
    systemctl disable --now openobserve 2>/dev/null || true
    rm -f /etc/systemd/system/openobserve.service "$OPENOBSERVE_SERVICE"
    systemctl daemon-reload || true
    rm -rf "$OPENOBSERVE_DIR" "$OPENOBSERVE_DATA" /etc/openobserve
    userdel openobserve 2>/dev/null || true
    _unregister_panel_service openobserve
    echo "✔  OpenObserve removed (data in ${OPENOBSERVE_DATA} deleted)."
}
