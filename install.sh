#!/bin/bash
set -euo pipefail
PATH=/usr/sbin:/usr/bin:/sbin:/bin
umask 022

base=/opt/fanctl
cli=/usr/local/bin/fanctl
unit=/etc/systemd/system/fanctl.service
source_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
files=(fanctl daemon.py config.toml fanctl.service install.sh)

die() { printf 'fanctl: %s\n' "$*" >&2; exit 1; }
usage() {
    printf '%s\n' 'sudo ./install.sh install             Select fan and PWM polarity, install and enable; do not start' \
        'sudo ./install.sh uninstall           Remove fanctl, keep config.toml' \
        'sudo ./install.sh uninstall --purge   Also remove config.toml'
}

check_link() {
    if [[ -L $1 ]]; then
        [[ $(readlink -m -- "$1") == "$2" ]] || die "Foreign link: $1"
    elif [[ -e $1 ]]; then
        die "Refusing to replace $1"
    fi
}

require_stopped() {
    local state
    state=$(systemctl show --property=ActiveState --value fanctl.service) ||
        die "Cannot verify fanctl.service state"
    case "$state" in
        inactive|failed) return 0 ;;
        *) die "fanctl.service is $state. Run 'sudo systemctl stop fanctl' before installing." ;;
    esac
}

cleanup_stage() {
    rm -f -- "$stage/daemon.py" "$stage/config.toml"
    rmdir -- "$stage"
}

install_app() {
    local f config="$source_dir/config.toml"
    require_stopped
    for f in "${files[@]}"; do
        [[ -f $source_dir/$f && ! -L $source_dir/$f ]] || die "Missing or unsafe file: $f"
        if [[ $source_dir != "$base" && -e $base/$f && $f != config.toml ]]; then
            cmp -s "$source_dir/$f" "$base/$f" || die "Different file already exists: $base/$f"
        fi
    done

    # Keep interactive selection and validation away from the installed files.
    if [[ -f $base/config.toml ]]; then config="$base/config.toml"; fi
    stage=$(mktemp -d)
    trap cleanup_stage EXIT
    install -m 644 "$source_dir/daemon.py" "$stage/daemon.py"
    install -m 644 "$config" "$stage/config.toml"
    systemd-analyze verify "$source_dir/fanctl.service"
    /usr/bin/python3 -IB "$stage/daemon.py" --select-fan

    # Someone may have started the service while the prompts were open.
    require_stopped
    if [[ $source_dir != "$base" ]]; then
        install -d -m 755 -o root -g root "$base"
        for f in "${files[@]}"; do
            if [[ $f == config.toml || -f $base/$f ]]; then continue; fi
            install -m 644 "$source_dir/$f" "$base/$f"
        done
    fi
    chown root:root "$base"
    chmod 755 "$base"
    mv -fT -- "$stage/config.toml" "$base/config.toml"
    for f in "${files[@]}"; do
        chown root:root "$base/$f"
        chmod 644 "$base/$f"
    done
    chmod 755 "$base/fanctl" "$base/install.sh"
    if [[ ! -d /usr/local/bin ]]; then install -d /usr/local/bin; fi
    if [[ ! -L $cli ]]; then ln -s "$base/fanctl" "$cli"; fi
    systemctl daemon-reload
    systemctl enable "$base/fanctl.service"
    printf '%s\n' 'Enabled at boot. To start: sudo systemctl start fanctl' \
        'Open: fanctl    Check: fanctl status'
}

uninstall_app() {
    local f
    [[ -f $base/fanctl.service ]] || die "Not installed"
    grep -Fxq "ExecStart=/usr/bin/python3 -IB $base/daemon.py" "$base/fanctl.service" || die "Unknown service"
    cmp -s "$source_dir/fanctl.service" "$base/fanctl.service" || die "Unexpected unit file"
    if [[ -L $unit ]]; then
        systemctl stop fanctl.service
        systemctl disable fanctl.service
    elif systemctl is-active --quiet fanctl.service; then
        die "Service active but its unit link is missing; stop it first"
    fi
    if [[ -L $unit ]]; then unlink "$unit"; fi
    if [[ -L $cli ]]; then unlink "$cli"; fi
    systemctl daemon-reload
    for f in "${files[@]}"; do
        if [[ $f == config.toml && $1 != --purge ]]; then continue; fi
        if [[ -f $base/$f ]]; then unlink "$base/$f"; fi
    done
    if [[ -f $base/config.toml ]]; then
        printf 'Kept %s/config.toml\n' "$base"
    else
        rmdir --ignore-fail-on-non-empty "$base"
    fi
    printf '%s\n' 'Uninstalled. Stopping the running service requests full speed, not BIOS control.'
}

case "${1:-}" in
    ""|help|--help|-h) usage; exit 0 ;;
    install) [[ $# == 1 ]] || { usage; exit 2; } ;;
    uninstall) [[ $# == 1 || ( $# == 2 && $2 == --purge ) ]] || { usage; exit 2; } ;;
    *) usage; exit 2 ;;
esac
[[ $EUID == 0 ]] || die "Use sudo"
[[ ! -L $base ]] || die "Refusing symlink: $base"
for f in "${files[@]}"; do
    [[ ! -L $base/$f ]] || die "Refusing symlink: $base/$f"
    if [[ -e $base/$f ]]; then
        [[ -f $base/$f && $(stat -c %h "$base/$f") == 1 ]] || die "Unsafe file: $base/$f"
    fi
done
check_link "$cli" "$base/fanctl"
check_link "$unit" "$base/fanctl.service"
check_link "/etc/systemd/system/multi-user.target.wants/fanctl.service" "$base/fanctl.service"
if [[ $1 == install ]]; then
    install_app
else
    uninstall_app "${2:-}"
fi
