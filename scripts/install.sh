#!/usr/bin/env sh
# Optionally installs t3-tools launcher symlink, Agent Skills symlinks, and/or global mise task includes.
set -eu

REPO_ROOT="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd -P)"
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
    --bin-dir)
      if [ "$#" -lt 2 ]; then
        printf "Option --bin-dir requires a directory argument.\n" >&2
        exit 2
      fi
      BIN_DIR="$2"
      shift
      ;;
    --skills-dir)
      if [ "$#" -lt 2 ]; then
        printf "Option --skills-dir requires a directory argument.\n" >&2
        exit 2
      fi
      if [ -z "$SKILLS_DIR" ]; then
        SKILLS_DIR="$2"
      else
        SKILLS_DIR="${SKILLS_DIR}
$2"
      fi
      shift
      ;;
    --mise-config)
      if [ "$#" -lt 2 ]; then
        printf "Option --mise-config requires a file path argument.\n" >&2
        exit 2
      fi
      MISE_CONFIG="$2"
      shift
      ;;
    -h|--help)
      cat <<'EOF'
Usage: install.sh [--bin] [--skills] [--mise-global] [--all] [--uninstall] [--dry-run]
                  [--bin-dir DIR] [--skills-dir DIR]... [--mise-config FILE]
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
  printf "Nothing selected. Pass --bin, --skills, --mise-global, or --all (add --dry-run to preview, --uninstall to remove).\n"
  exit 0
fi

log() {
  if [ "$DRY_RUN" -eq 1 ]; then
    printf "[dry-run] %s\n" "$1"
  else
    printf "%s\n" "$1"
  fi
}

check_bin_on_path() {
  dir_norm="${1%/}"
  case ":${PATH:-}:" in
    *":${dir_norm}:"*|*":${dir_norm}/:"*) ;;
    *)
      printf "Warning: %s is not currently on PATH. Add it to your shell profile to run 't3-tools' globally.\n" "$1" >&2
      ;;
  esac
}

if [ "$DO_BIN" -eq 1 ]; then
  TARGET="${BIN_DIR%/}/t3-tools"
  if [ "$UNINSTALL" -eq 1 ]; then
    if [ -L "$TARGET" ]; then
      log "Remove $TARGET"
      [ "$DRY_RUN" -eq 1 ] || rm -f "$TARGET"
    elif [ -e "$TARGET" ]; then
      printf "Warning: skipping non-symlink target %s\n" "$TARGET" >&2
    fi
  else
    if [ -e "$TARGET" ] && [ ! -L "$TARGET" ]; then
      printf "Error: refusing to overwrite existing non-symlink file: %s\n" "$TARGET" >&2
      exit 1
    fi
    log "Link $TARGET -> $REPO_ROOT/bin/t3-tools"
    if [ "$DRY_RUN" -eq 0 ]; then
      mkdir -p "$BIN_DIR"
      chmod +x "$REPO_ROOT/bin/t3-tools"
      rm -f "$TARGET"
      ln -s "$REPO_ROOT/bin/t3-tools" "$TARGET"
    fi
    check_bin_on_path "$BIN_DIR"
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
      [ -f "$skill_path/SKILL.md" ] || continue
      skill_name="$(basename -- "$skill_path")"
      link_path="${dest_root%/}/$skill_name"
      if [ "$UNINSTALL" -eq 1 ]; then
        if [ -L "$link_path" ]; then
          log "Remove skill link $link_path"
          [ "$DRY_RUN" -eq 1 ] || rm -f "$link_path"
        elif [ -e "$link_path" ]; then
          printf "Warning: skipping non-symlink path %s\n" "$link_path" >&2
        fi
      else
        if [ -e "$link_path" ] && [ ! -L "$link_path" ]; then
          printf "Error: refusing to overwrite existing non-symlink path: %s\n" "$link_path" >&2
          exit 1
        fi
        log "Link skill $skill_name: $link_path -> $skill_path"
        if [ "$DRY_RUN" -eq 0 ]; then
          mkdir -p "$dest_root"
          rm -f "$link_path"
          ln -s "$skill_path" "$link_path"
        fi
      fi
    done
  done
fi

# Copy over the existing file so a symlinked config (e.g. from dotfiles) stays a symlink.
replace_config() {
  cat "$1" > "$MISE_CONFIG"
  rm -f "$1"
}

# The line-based editor only understands a [task_config] table whose includes array
# is empty, opens a multi-line list, or holds plain strings without brackets.
can_edit_config() {
  awk -v sq="'" '
    /^[[:space:]]*["]?task_config["]?[[:space:]]*[.=]/ { bad = 1 }
    /^[[:space:]]*\[\[?[[:space:]]*["]?task_config/ {
      if ($0 !~ /^[[:space:]]*\[task_config\][[:space:]]*(#.*)?$/) bad = 1
    }
    /^[[:space:]]*\[/ { in_tc = ($0 ~ /^[[:space:]]*\[task_config\]/) }
    in_tc && /^[[:space:]]*["]?includes["]?[[:space:]]*=/ {
      line = $0
      sub(/^[^=]*=[[:space:]]*/, "", line)
      str = "(\"[^]\"\\[]*\"|" sq "[^]" sq "[]*" sq ")"
      one_line = "^\\[[[:space:]]*(" str "([[:space:]]*,[[:space:]]*" str ")*[[:space:]]*,?)?[[:space:]]*\\][[:space:]]*(#.*)?$"
      if ($0 !~ /^[[:space:]]*includes/ || (line !~ /^\[[[:space:]]*(#.*)?$/ && line !~ one_line)) bad = 1
    }
    END { exit bad }
  ' "$1"
}

if [ "$DO_MISE" -eq 1 ]; then
  GLOB_PATH="$REPO_ROOT/tools/*/mise.tasks.toml"
  ENTRY="  \"$GLOB_PATH\", # t3-tools-managed"
  if [ "$UNINSTALL" -eq 1 ]; then
    if [ -f "$MISE_CONFIG" ] && grep -Fq '# t3-tools-managed' "$MISE_CONFIG"; then
      log "Remove t3-tools include from $MISE_CONFIG"
      if [ "$DRY_RUN" -eq 0 ]; then
        TMP_FILE="${MISE_CONFIG}.tmp.$$"
        grep -v '# t3-tools-managed' "$MISE_CONFIG" > "$TMP_FILE" || true
        replace_config "$TMP_FILE"
      fi
    fi
  else
    if [ -f "$MISE_CONFIG" ] && grep -Fq "$GLOB_PATH" "$MISE_CONFIG"; then
      log "Already present in $MISE_CONFIG"
    elif [ -f "$MISE_CONFIG" ] && ! can_edit_config "$MISE_CONFIG"; then
      printf 'Error: cannot safely edit %s. Add this entry to task_config.includes yourself:\n  "%s"\n' \
        "$MISE_CONFIG" "$GLOB_PATH" >&2
      exit 1
    else
      log "Include '$GLOB_PATH' in $MISE_CONFIG"
      if [ "$DRY_RUN" -eq 0 ]; then
        mkdir -p "$(dirname -- "$MISE_CONFIG")"
        if [ ! -f "$MISE_CONFIG" ]; then
          printf '[task_config]\nincludes = [\n%s\n]\n' "$ENTRY" > "$MISE_CONFIG"
        else
          TMP_FILE="${MISE_CONFIG}.tmp.$$"
          awk -v entry="$ENTRY" '
            BEGIN { in_tc = 0; inserted = 0; seen_tc = 0 }
            # [[array.of.tables]] header: ends [task_config] like any other header.
            /^[[:space:]]*\[\[/ {
              if (in_tc && !inserted) {
                print "includes = ["
                print entry
                print "]"
                inserted = 1
              }
              in_tc = 0
              print $0
              next
            }
            /^[[:space:]]*\[[^]]+\][[:space:]]*(#.*)?$/ {
              if (in_tc && !inserted) {
                print "includes = ["
                print entry
                print "]"
                inserted = 1
              }
              hdr = $0
              sub(/^[[:space:]]*/, "", hdr)
              sub(/[[:space:]]*(#.*)?$/, "", hdr)
              if (hdr == "[task_config]") {
                in_tc = 1
                seen_tc = 1
              } else {
                in_tc = 0
              }
              print $0
              next
            }
            in_tc && !inserted && /^[[:space:]]*includes[[:space:]]*=[[:space:]]*\[/ {
              line = $0
              open_pos = index(line, "[")
              rest = substr(line, open_pos + 1)
              close_pos = index(rest, "]")
              if (close_pos > 0) {
                before = substr(line, 1, open_pos)
                inner = substr(rest, 1, close_pos - 1)
                after = substr(rest, close_pos + 1)
                gsub(/^[[:space:]]+|[[:space:]]+$/, "", inner)
                print before
                print entry
                if (inner != "") {
                  print "  " inner
                }
                print "]" after
              } else {
                print line
                print entry
              }
              inserted = 1
              next
            }
            { print $0 }
            END {
              if (!inserted) {
                if (in_tc) {
                  print "includes = ["
                  print entry
                  print "]"
                } else if (!seen_tc) {
                  print ""
                  print "[task_config]"
                  print "includes = ["
                  print entry
                  print "]"
                }
              }
            }
          ' "$MISE_CONFIG" > "$TMP_FILE"
          replace_config "$TMP_FILE"
        fi
      fi
    fi
  fi
fi
