#!/bin/sh
set -eu

TARBALL_URL=${CLAUDE_PROFILES_TARBALL_URL:-https://github.com/dmytromykhailiuk/claude-profiles/archive/refs/heads/main.tar.gz}

say() { printf '%s\n' "$*"; }
warn() { printf 'claude-profiles: %s\n' "$*" >&2; }
fail() { warn "$*"; exit 1; }

is_source() {
  [ -f "$1/bin/claude-profile" ] && [ -f "$1/bin/claude-profile-launch" ] && [ -d "$1/lib/claude_profiles" ]
}

main() {
  [ -n "${HOME:-}" ] || fail "HOME is not set"

  data_home=${XDG_DATA_HOME:-$HOME/.local/share}
  root="$data_home/claude-profiles"
  bin_dir=${CLAUDE_PROFILE_BIN_DIR:-$HOME/.local/bin}
  case "$bin_dir" in
    /*) ;;
    *) bin_dir="$PWD/$bin_dir" ;;
  esac

  command -v python3 >/dev/null 2>&1 || fail "python3 is required (3.10 or newer)"
  python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' \
    || fail "python3 $(python3 -c 'import platform; print(platform.python_version())') is too old; 3.10 or newer is required"

  tmp=""
  cleanup() { if [ -n "$tmp" ]; then rm -rf "$tmp"; tmp=""; fi; }
  trap cleanup EXIT
  trap 'cleanup; exit 130' INT
  trap 'cleanup; exit 143' TERM

  src=""
  if [ -n "${CLAUDE_PROFILES_SOURCE:-}" ]; then
    is_source "$CLAUDE_PROFILES_SOURCE" || fail "$CLAUDE_PROFILES_SOURCE is not a claude-profiles checkout"
    src=$(cd "$CLAUDE_PROFILES_SOURCE" && pwd -P)
  else
    case "$0" in
      */install.sh|install.sh)
        here=$(cd "$(dirname "$0")" 2>/dev/null && pwd -P) || here=""
        if [ -n "$here" ] && is_source "$here"; then src=$here; fi
        ;;
    esac
  fi

  if [ -z "$src" ]; then
    tmp=$(mktemp -d "${TMPDIR:-/tmp}/claude-profiles.XXXXXX")
    say "downloading $TARBALL_URL"
    if command -v curl >/dev/null 2>&1; then
      curl -fsSL "$TARBALL_URL" -o "$tmp/src.tar.gz" || fail "download failed"
    elif command -v wget >/dev/null 2>&1; then
      wget -qO "$tmp/src.tar.gz" "$TARBALL_URL" || fail "download failed"
    else
      fail "curl or wget is required to download claude-profiles"
    fi
    mkdir "$tmp/x"
    tar -xzf "$tmp/src.tar.gz" -C "$tmp/x" || fail "cannot unpack the download"
    for d in "$tmp"/x/*; do
      if is_source "$d"; then src=$d; break; fi
    done
    [ -n "$src" ] || fail "the download does not look like claude-profiles"
  fi

  mkdir -p "$data_home"
  root_real=""
  [ -d "$root" ] && root_real=$(cd "$root" && pwd -P)
  if [ "$root_real" = "$src" ]; then
    say "using the installed copy in $root"
  else
    new="$root.new.$$"
    old="$root.old.$$"
    rm -rf "$new"
    mkdir -p "$new"
    (cd "$src" && tar -cf - --exclude .git --exclude node_modules --exclude __pycache__ --exclude '*.pyc' .) \
      | (cd "$new" && tar -xf -)
    if [ -e "$root" ]; then mv "$root" "$old"; fi
    mv "$new" "$root"
    rm -rf "$old"
    say "installed $src -> $root"
  fi
  chmod +x "$root/bin/claude-profile" "$root/bin/claude-profile-launch"
  if [ -f "$root/plugin/.claude-plugin/plugin.json" ]; then
    say "/switch-profile plugin: $root/plugin"
  else
    warn "the /switch-profile plugin is missing from $root/plugin"
  fi

  mkdir -p "$bin_dir"
  for name in claude-profile claude-profile-launch; do
    target="$bin_dir/$name"
    if [ -e "$target" ] && [ ! -L "$target" ]; then
      fail "$target exists and is not a symlink; move it away and run the installer again"
    fi
    ln -sfn "$root/bin/$name" "$target"
    say "linked $target"
  done

  if [ -n "${CLAUDE_PROFILE_BIN_DIR:-}" ]; then
    PYTHONPATH="$root/lib" python3 -c 'import sys; from claude_profiles.config import record_bin_dir; record_bin_dir(sys.argv[1])' "$bin_dir" || warn "could not record $bin_dir in the config; set CLAUDE_PROFILE_BIN_DIR when running claude-profile"
  fi

  command -v claude >/dev/null 2>&1 || warn "claude (Claude Code) is not on PATH; install it before launching profiles"
  command -v node >/dev/null 2>&1 || warn "node is not on PATH; only needed for 'setup --statusline full' (the tag status line works without it)"

  case ":${PATH:-}:" in
    *":$bin_dir:"*) ;;
    *)
      say ""
      say "$bin_dir is not on your PATH. Add this to your shell profile:"
      say "  export PATH=\"$bin_dir:\$PATH\""
      ;;
  esac

  say ""
  say "next steps:"
  say "  claude-profile init --default <name>     # e.g. personal; uses ~/.claude"
  say "  claude-profile add work                  # creates work-claude with its own login"
  say "  claude-profile setup [--statusline full] # session hook and the status line"
  say "  claude-profile setup --plugin            # /switch-profile in every profile"
  say "  claude-profile migrate-legacy            # only if the old single-file claude-profile was installed"
  say "  work-claude, then /login inside it"
}

main "$@"
