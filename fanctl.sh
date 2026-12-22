#!/bin/bash
set -euo pipefail
PATH=/usr/sbin:/usr/bin:/sbin:/bin
umask 022

base=/opt/fanctl
lock_file=/run/fanctl-manager.lock
bin_dir=/usr/local/bin
cli=$bin_dir/fanctl
unit=/etc/systemd/system/fanctl.service
wants=/etc/systemd/system/multi-user.target.wants/fanctl.service
source_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
files=(fanctl daemon.py config.toml fanctl.service fanctl.sh)

die() { printf 'fanctl: %s\n' "$*" >&2; exit 1; }

lock_action() {
    # The action process holds fd 9 through its EXIT trap. Keep the lock
    # outside the service's runtime directory, which disappears on stop.
    umask 077
    exec 9>>"$lock_file"
    umask 022
    flock -n 9 || die "Manager busy or lock unavailable. Try again later."
}

confirm() {
    local answer
    while true; do
        printf '%s %s (q to cancel): ' "$1" "$2"
        IFS= read -r answer || exit 0
        case "$answer" in
            [Yy]|[Yy][Ee][Ss]) return 0 ;;
            [Nn]|[Nn][Oo]) return 1 ;;
            "") [[ $2 == "[Y/n]" ]] && return 0; return 1 ;;
            [Qq]) exit 0 ;;
        esac
    done
}

check_link() {
    if [[ -L $1 ]]; then
        [[ $(readlink -m -- "$1") == "$2" ]] || die "Foreign link: $1"
    elif [[ -e $1 ]]; then
        die "Refusing to replace $1"
    fi
}

check_paths() {
    local f
    [[ ! -L $base ]] || die "Refusing symlink: $base"
    for f in "${files[@]}"; do
        [[ ! -L $base/$f ]] || die "Refusing symlink: $base/$f"
        if [[ -e $base/$f ]]; then
            [[ -f $base/$f && $(stat -c %h "$base/$f") == 1 ]] || die "Unsafe file: $base/$f"
        fi
    done
    check_link "$cli" "$base/fanctl"
    check_link "$unit" "$base/fanctl.service"
    check_link "$wants" "$base/fanctl.service"
}

has_links() {
    # A retained config or an in-place checkout alone is not an installation.
    [[ -L $cli || -L $unit || -L $wants ]]
}

installation_complete() {
    # The boot link is optional: a disabled service must still be startable.
    [[ -L $cli && -L $unit && -x $base/fanctl && -x $base/fanctl.sh &&
       -f $base/fanctl.service && -f $base/daemon.py && -f $base/config.toml ]]
}

require_installed() {
    has_links || die "Not installed"
    [[ -f $base/fanctl.service ]] || die "Missing installed unit file"
    grep -Fxq "ExecStart=/usr/bin/python3 -IB $base/daemon.py" "$base/fanctl.service" || die "Unknown service"
    cmp -s "$source_dir/fanctl.service" "$base/fanctl.service" || die "Unexpected unit file"
}

check_unit() {
    local path
    path=$(systemctl show --property=FragmentPath --value fanctl.service) ||
        die "Cannot verify systemd unit"
    if [[ -n $path && $(readlink -m -- "$path") != "$base/fanctl.service" ]]; then
        die "Foreign systemd unit: $path"
    fi
}

service_state() {
    systemctl show --property=ActiveState --value fanctl.service
}

run_daemon() {
    /usr/bin/python3 -IB "$1/daemon.py" "$2"
}

require_stopped() {
    local state
    state=$(service_state) || die "Cannot verify fanctl.service state"
    case "$state" in
        inactive|failed) return 0 ;;
        *) die "Service is $state. Stop it first." ;;
    esac
}

require_installable() {
    if installation_complete; then die "Already installed. Use Configure Fan to change settings."; fi
    require_stopped
}

cleanup_stage() {
    rm -f -- "$stage/daemon.py" "$stage/config.toml"
    rmdir -- "$stage"
}

prepare_config() {
    local app=$1 config=$2
    stage=$(mktemp -d)
    trap cleanup_stage EXIT
    install -m 644 "$app/daemon.py" "$stage/daemon.py"
    install -m 644 "$config" "$stage/config.toml"
    run_daemon "$stage" "$3"
}

configure_fan() {
    require_stopped
    prepare_config "$base" "$base/config.toml" --select-fan
    # A service could have started while the user was selecting a fan.
    check_paths
    check_unit
    require_installed
    require_stopped
    mv -fT -- "$stage/config.toml" "$base/config.toml"
    printf '%s\n' 'Configuration saved. The service remains stopped.'
}

start_service() {
    local action=$1
    installation_complete || die "Incomplete installation. Stop the service and retry Install (1)."
    if [[ $action == restart ]]; then
        [[ $(service_state) == active ]] || die "Service is not running"
    else
        require_stopped
    fi
    systemctl "$action" fanctl.service || die "Cannot $action service. Check journalctl -u fanctl."
    # Type=notify reports readiness after writing the first sensor sample.
    [[ $(service_state) == active ]] || die "Service did not become active. Check journalctl -u fanctl."
    "$base/fanctl" status || die "Service started but the sensor check failed. Check journalctl -u fanctl."
}

install_app() {
    local f config="$source_dir/config.toml" option=--select-fan
    require_installable
    for f in "${files[@]}"; do
        [[ -f $source_dir/$f && ! -L $source_dir/$f ]] || die "Missing or unsafe file: $f"
        if [[ $source_dir != "$base" && -e $base/$f && $f != config.toml ]]; then
            cmp -s "$source_dir/$f" "$base/$f" || die "Different file already exists: $base/$f"
        fi
    done
    systemd-analyze verify "$source_dir/fanctl.service"
    if [[ -f $base/config.toml ]] && { [[ $source_dir != "$base" ]] || has_links; } &&
            confirm "Reuse $base/config.toml?" "[Y/n]"; then
        config="$base/config.toml"
        option=--check
    fi
    prepare_config "$source_dir" "$config" "$option"
    check_paths
    check_unit
    require_installable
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
    chmod 755 "$base/fanctl" "$base/fanctl.sh"
    if [[ ! -d $bin_dir ]]; then install -d "$bin_dir"; fi
    if [[ ! -L $cli ]]; then ln -s "$base/fanctl" "$cli"; fi
    systemctl daemon-reload
    if [[ ! -L $wants ]]; then
        set_autostart enable
    elif [[ ! -L $unit ]]; then
        systemctl link "$base/fanctl.service"
    fi
    check_paths
    check_unit
    start_service start
    printf '%s\n' 'Installed, enabled at boot and running in AUTO.' \
        'Open: fanctl    Manage: sudo /opt/fanctl/fanctl.sh'
}

stop_service() {
    local state
    state=$(service_state) || die "Cannot verify service state"
    case "$state" in
        active|activating|reloading) ;;
        *) die "Cannot stop service: $state" ;;
    esac
    systemctl stop fanctl.service || die "Stop failed. Check the service and fan speed."
    require_stopped
    # ExecStopPost uses the live channel and polarity, not a possibly edited config.
    if [[ $(systemctl show --property=Result --value fanctl.service) == success ]]; then
        printf '%s\n' 'Service stopped. Full speed requested.'
    else
        printf '%s\n' 'WARNING: Cannot verify full speed. Check the fans immediately.' >&2
    fi
}

restore_autostart() {
    if systemctl enable "$base/fanctl.service" && [[ -L $unit && -L $wants ]]; then
        printf '%s\n' 'Restored service registration and auto start.' >&2
    else
        printf '%s\n' 'WARNING: Cannot restore service registration and auto start.' >&2
    fi
}

set_autostart() {
    if [[ $1 == enable ]]; then
        [[ ! -L $wants ]] || die "Auto start is already enabled"
        systemctl enable "$base/fanctl.service"
        [[ -L $unit && -L $wants ]] || die "Auto start was not enabled"
        printf '%s\n' 'Auto start enabled. Current service state unchanged.'
    else
        [[ -L $wants ]] || die "Auto start is already disabled"
        trap restore_autostart EXIT
        systemctl disable fanctl.service
        # Disabling an external unit may also remove the link used for manual starts.
        if [[ ! -L $unit ]]; then systemctl link "$base/fanctl.service"; fi
        [[ ! -L $wants && -L $unit ]] || die "Cannot verify auto start settings"
        trap - EXIT
        printf '%s\n' 'Auto start disabled. Current service state unchanged.'
    fi
}

uninstall_app() {
    local f state purge=${1:-}
    confirm "Uninstall fanctl and stop the service?" "[y/N]" || return 0
    if [[ -z $purge && -f $base/config.toml ]] &&
            confirm "Purge $base/config.toml?" "[y/N]"; then
        purge=--purge
    fi
    check_paths
    check_unit
    require_installed
    state=$(service_state) || die "Cannot verify service state"
    case "$state" in
        active|activating|reloading|inactive|failed) ;;
        *) die "Cannot uninstall while service is $state" ;;
    esac
    # Keep the shutdown hook loaded. If stopping fails, restore the unit and boot links.
    if [[ -L $wants ]]; then
        trap restore_autostart EXIT
        systemctl disable --no-reload fanctl.service
    fi
    if [[ $state == inactive || $state == failed ]]; then
        require_stopped
        # The saved channel or polarity may have changed since the last stop.
        run_daemon "$base" --check ||
            printf '%s\n' 'WARNING: Hardware check failed. PWM unchanged. Check the fans immediately.' >&2
    else
        stop_service
    fi
    require_stopped
    check_paths
    [[ ! -L $wants ]] || die "Failed to disable auto start"
    trap - EXIT
    if [[ -L $unit ]]; then unlink "$unit"; fi
    systemctl daemon-reload
    if [[ -L $cli ]]; then unlink "$cli"; fi
    for f in "${files[@]}"; do
        if [[ $f == config.toml && $purge != --purge ]]; then continue; fi
        if [[ -f $base/$f ]]; then unlink "$base/$f"; fi
    done
    if [[ -f $base/config.toml ]]; then
        printf 'Kept %s/config.toml\n' "$base"
    else
        rmdir --ignore-fail-on-non-empty "$base"
    fi
    printf '%s\n' 'Uninstalled. Reboot to restore your BIOS fan settings.'
}

run_action() {
    if [[ $1 != check ]]; then lock_action; fi
    check_paths
    if [[ $1 != check ]]; then check_unit; fi
    case "$1" in
        install) install_app; return ;;
        check)
            local app=$source_dir
            if has_links; then require_installed; app=$base; fi
            run_daemon "$app" --check
            return ;;
    esac
    require_installed
    case "$1" in
        uninstall) uninstall_app "${2:-}" ;;
        start|restart) start_service "$1" ;;
        stop) stop_service ;;
        configure) configure_fan ;;
        enable|disable) set_autostart "$1" ;;
    esac
}

menu() {
    local choice state boot actions=(exit install uninstall start stop restart configure enable disable check)
    while true; do
        printf '\n  X99 PWM Fan Control\n  --------------------------------------\n'
        if installation_complete; then
            state=$(service_state) || state=unknown
            boot=disabled
            if [[ -L $wants ]]; then boot=enabled; fi
            printf '  Installed | Service: %s | Boot: %s\n' "$state" "$boot"
        elif has_links; then
            printf '  Incomplete installation. Stop the service and retry Install (1).\n'
        else
            printf '  Not installed\n'
        fi
        printf '%s\n' '' \
            '  1. Install             6. Configure fan' \
            '  2. Uninstall           7. Enable auto start' \
            '  3. Start service       8. Disable auto start' \
            '  4. Stop service        9. Check hardware' \
            '  5. Restart service     0. Exit' ''
        printf '  Select an option: '
        IFS= read -r choice || return 0
        case "$choice" in
            0|q|Q) return 0 ;;
            [1-9])
                # Keep errexit and cleanup traps local to the action, then redisplay the menu.
                set +e
                (set -e; run_action "${actions[$choice]}")
                set -e
                if [[ ! -f $source_dir/fanctl.sh ]]; then return 0; fi
                ;;
            *) printf '  Choose a number from 0 to 9.\n' ;;
        esac
    done
}

main() {
    [[ $EUID == 0 ]] || die "Run as root or use sudo ./fanctl.sh"
    command -v flock >/dev/null || die "Missing flock. Install util-linux first."
    if [[ $# == 0 ]]; then menu; return; fi
    case "$1" in
        uninstall) [[ $# == 1 || ( $# == 2 && $2 == --purge ) ]] || die "Usage: fanctl.sh uninstall [--purge]" ;;
        install|start|stop|restart|configure|enable|disable|check) [[ $# == 1 ]] || die "Unexpected arguments" ;;
        *) die "Run sudo ./fanctl.sh for the management menu" ;;
    esac
    run_action "$@"
}

if [[ ${BASH_SOURCE[0]} == "$0" ]]; then main "$@"; fi
