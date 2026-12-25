#!/usr/bin/env sh
# Optionally installs t3-tools launcher symlink, Agent Skills symlinks, and/or global mise task includes.
set -eu

REPO_ROOT="$(CDPATH= cd -- "$(dirname "$0")/.." && pwd)"
BIN_DIR="${HOME}/.local/bin"
SKILLS_DIR=""
MISE_CONFIG="${XDG_CONFIG_HOME:-${HOME}/.config}/mise/config.toml"

DO_BIN=0
DO_SKILLS=0
DO_MISE=0
UNINSTALL=0
DRY_RUN=0

while [ "$#" -gt 0 ]; do
  case "$1" in
    --bin) DO_BIN=1 ;;
    --skills) DO_SKILLS=1 ;;
    --mise-global) DO_MISE=1 ;;
    --all) DO_BIN=1; DO_SKILLS=1; DO_MISE=1 ;;
    --uninstall) UNINSTALL=1 ;;
    --dry-run) DRY_RUN=1 ;;
    --bin-dir) BIN_DIR="$2"; shift ;;
    --skills-dir) SKILLS_DIR="$2"; shift ;;
    -h|--help)
      cat <<'EOF'
Usage: install.sh [--bin] [--skills] [--mise-global] [--all] [--uninstall] [--dry-run]
                  [--bin-dir DIR] [--skills-dir DIR]
EOF
      exit 0
      ;;
    *)
      printf "Unknown option: %s\n" "$1" >&2
      exit 2
      ;;
  esac
  shift
done

if [ "$DO_BIN" -eq 0 ] && [ "$DO_SKILLS" -eq 0 ] && [ "$DO_MISE" -eq 0 ]; then
  printf "Nothing selected. Pass --bin, --skills, --mise-global, or --all (add --dry-run to preview).\n"
  exit 0
fi

log() {
  if [ "$DRY_RUN" -eq 1 ]; then
    printf "[dry-run] %s\n" "$1"
  else
    printf "%s\n" "$1"
  fi
}

if [ "$DO_BIN" -eq 1 ]; then
  TARGET="$BIN_DIR/t3-tools"
  if [ "$UNINSTALL" -eq 1 ]; then
    if [ -L "$TARGET" ] || [ -f "$TARGET" ]; then
      log "Remove $TARGET"
      [ "$DRY_RUN" -eq 1 ] || rm -f "$TARGET"
    fi
  else
    log "Link $TARGET -> $REPO_ROOT/bin/t3-tools"
    if [ "$DRY_RUN" -eq 0 ]; then
      mkdir -p "$BIN_DIR"
      chmod +x "$REPO_ROOT/bin/t3-tools"
      ln -sfn "$REPO_ROOT/bin/t3-tools" "$TARGET"
    fi
  fi
fi

if [ "$DO_SKILLS" -eq 1 ]; then
  if [ -n "$SKILLS_DIR" ]; then
    TARGET_SKILL_DIRS="$SKILLS_DIR"
  else
    TARGET_SKILL_DIRS="${HOME}/.agents/skills"
    for cand in "${HOME}/.claude/skills" "${HOME}/.codex/skills" "${HOME}/.gemini/config/skills"; do
      if [ -d "$cand" ]; then
        TARGET_SKILL_DIRS="${TARGET_SKILL_DIRS}
${cand}"
      fi
    done
  fi
  printf '%s\n' "$TARGET_SKILL_DIRS" | while IFS= read -r dest_root; do
    [ -n "$dest_root" ] || continue
    for skill_path in "$REPO_ROOT"/skills/*; do
      [ -d "$skill_path" ] || continue
      skill_name="$(basename "$skill_path")"
      link_path="$dest_root/$skill_name"
      if [ "$UNINSTALL" -eq 1 ]; then
        if [ -L "$link_path" ]; then
          log "Remove skill link $link_path"
          [ "$DRY_RUN" -eq 1 ] || rm -f "$link_path"
        fi
      else
        log "Link skill $skill_name: $link_path -> $skill_path"
        if [ "$DRY_RUN" -eq 0 ]; then
          mkdir -p "$dest_root"
          ln -sfn "$skill_path" "$link_path"
        fi
      fi
    done
  done
fi

if [ "$DO_MISE" -eq 1 ]; then
  GLOB_PATH="$REPO_ROOT/tools/*/mise.tasks.toml"
  ENTRY="  \"$GLOB_PATH\", # t3-tools-managed"
  if [ "$UNINSTALL" -eq 1 ]; then
    if [ -f "$MISE_CONFIG" ]; then
      log "Remove t3-tools include from $MISE_CONFIG"
      if [ "$DRY_RUN" -eq 0 ]; then
        grep -v '# t3-tools-managed' "$MISE_CONFIG" > "${MISE_CONFIG}.tmp" || true
        mv "${MISE_CONFIG}.tmp" "$MISE_CONFIG"
      fi
    fi
  else
    log "Include '$GLOB_PATH' in $MISE_CONFIG"
    if [ "$DRY_RUN" -eq 0 ]; then
      mkdir -p "$(dirname "$MISE_CONFIG")"
      if [ ! -f "$MISE_CONFIG" ]; then
        printf '[task_config]\nincludes = [\n%s\n]\n' "$ENTRY" > "$MISE_CONFIG"
      elif ! grep -Fq "$GLOB_PATH" "$MISE_CONFIG"; then
        printf '\n[task_config]\nincludes = [\n%s\n]\n' "$ENTRY" >> "$MISE_CONFIG"
      fi
    fi
  fi
fi
