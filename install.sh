#!/bin/sh
# Installs golem from its latest release:
#   curl -fsSL https://raw.githubusercontent.com/Bdeering1/golem/main/install.sh | sh -s -- [--app | --no-app] [--yes]
set -eu

REPOSITORY=Bdeering1/golem
USAGE='usage: install.sh [--app | --no-app] [--yes]'

say() {
    printf 'golem install: %s\n' "$*"
}

fail() {
    printf 'golem install: %s\n' "$*" >&2
    exit 1
}

step() {
    description=$1
    shift
    say "$description"
    "$@" || fail "failed to $description"
}

install_uv() {
    uv_installer=$(curl -fsSL https://astral.sh/uv/install.sh) && printf '%s\n' "$uv_installer" | sh || return
    PATH="${UV_INSTALL_DIR:+$UV_INSTALL_DIR:}${XDG_BIN_HOME:+$XDG_BIN_HOME:}${XDG_DATA_HOME:+$XDG_DATA_HOME/../bin:}$HOME/.local/bin:$PATH"
    command -v uv >/dev/null
}

main() {
    app=ask
    is_yes=false
    for argument in "$@"; do
        case $argument in
            --app) app=yes ;;
            --no-app) app=no ;;
            --yes) is_yes=true ;;
            *) printf '%s\n' "$USAGE" >&2; exit 2 ;;
        esac
    done

    [ "$(uname -s)" = Darwin ] || fail "golem runs only on macOS"

    if [ "$app" = ask ] && [ "$is_yes" = true ]; then
        app=yes
    elif [ "$app" = ask ] && ( : </dev/tty ) 2>/dev/null; then
        printf 'Install the golem app? [y/N] ' >/dev/tty
        read -r answer </dev/tty || answer=
        case $answer in
            [yY]*) app=yes ;;
            *) app=no ;;
        esac
    elif [ "$app" = ask ]; then
        app=no
    fi

    if ! command -v uv >/dev/null; then
        step "install uv" install_uv
    fi

    say "find the latest golem release"
    release_url=$(curl -fsSLI -o /dev/null -w '%{url_effective}' "https://github.com/$REPOSITORY/releases/latest") ||
        fail "failed to find the latest golem release"
    case $release_url in
        */releases/tag/*) release_tag=${release_url##*/releases/tag/} ;;
        *) fail "golem has no release to install yet" ;;
    esac

    step "install golem $release_tag" uv tool install --reinstall "git+https://github.com/$REPOSITORY@$release_tag"
    tool_bin=$(uv tool dir --bin) || fail "failed to find uv's tool directory"
    # uv tool update-shell edits nothing when the directory is already on this script's PATH.
    say "add golem to PATH in new shells"
    uv tool update-shell || say "warning: if golem is missing in a new shell, add $tool_bin to PATH"
    PATH="$tool_bin:$PATH"
    step "install the launch agent" golem agent install

    if [ "$app" = yes ]; then
        step "install the golem app" golem app install
    else
        say "skipped the golem app; to install it later, run: golem app install"
    fi

    if ! command -v claude >/dev/null && ! command -v codex >/dev/null; then
        say "golem needs Claude Code or Codex. Install one of them:"
        say "  Claude Code: https://code.claude.com/docs/en/setup"
        say "  Codex: https://developers.openai.com/codex"
    fi
    if ! command -v gh >/dev/null; then
        say "gh is optional; golem uses it for PR status. Install it from https://cli.github.com/"
    fi
    say "done"
}

main "$@"
