#!/bin/bash
# Sync myskills into the cross-agent registry (~/.agents/skills) and Claude's view.
# Idempotent, safe for hooks.
# - Codex discovers ~/.agents/skills natively (skill root r1).
# - Gemini / T3 Antigravity shares ~/.agents/skills via ~/.gemini/config/skills symlink.
# - Claude uses per-skill symlinks under ~/.claude/skills (keeps Claude-only skills intact).
# Runs from git post-commit — caller may be the user, Claude, Codex, or Gemini; a sandboxed
# caller (e.g. codex workspace-write) cannot write outside the repo, so failures WARN loudly.
set -u
MYSKILLS="$HOME/Projects/myskills"
AGENTS="$HOME/.agents/skills"
CLAUDE="$HOME/.claude/skills"
GEMINI_SKILLS="$HOME/.gemini/config/skills"
failed=0
agent_paths=()

# 1. Register new myskills into ~/.agents/skills
for d in "$MYSKILLS"/*/; do
  [ -d "$d" ] || continue
  n=$(basename "$d")
  [ -f "$d/SKILL.md" ] || continue
  if [ ! -e "$AGENTS/$n" ] && [ ! -L "$AGENTS/$n" ]; then
    if ln -s "$MYSKILLS/$n" "$AGENTS/$n" 2>/dev/null; then
      echo "sync-skills: registered $n (agents)"
      agent_paths+=("skills/$n")
    else
      failed=1
    fi
  fi
done

# 2. Prune dangling symlinks in ~/.agents/skills that pointed into myskills
for link in "$AGENTS"/*; do
  [ -L "$link" ] || continue
  [ -e "$link" ] && continue
  target=$(readlink "$link")
  case "$target" in
    "$MYSKILLS"/*)
      n=$(basename "$link")
      if rm "$link" 2>/dev/null; then
        echo "sync-skills: pruned dangling $n (agents)"
        agent_paths+=("skills/$n")
      else
        failed=1
      fi
      ;;
  esac
done

# 3. Sync all public skills from ~/.agents/skills into ~/.claude/skills
for d in "$AGENTS"/*; do
  [ -e "$d" ] || continue
  [ -f "$d/SKILL.md" ] || continue
  n=$(basename "$d")
  if [ ! -e "$CLAUDE/$n" ] && [ ! -L "$CLAUDE/$n" ]; then
    if ln -s "../../.agents/skills/$n" "$CLAUDE/$n" 2>/dev/null; then
      echo "sync-skills: registered $n (claude)"
    else
      failed=1
    fi
  fi
done

# 4. Prune dangling symlinks in ~/.claude/skills that pointed into ~/.agents/skills
for link in "$CLAUDE"/*; do
  [ -L "$link" ] || continue
  [ -e "$link" ] && continue
  target=$(readlink "$link")
  case "$target" in
    ../../.agents/skills/*|"$AGENTS"/*)
      n=$(basename "$link")
      if rm "$link" 2>/dev/null; then
        echo "sync-skills: pruned dangling $n (claude)"
      else
        failed=1
      fi
      ;;
  esac
done

# 5. Remind if Gemini directory symlink is missing
if [ ! -L "$GEMINI_SKILLS" ] || [ "$(readlink "$GEMINI_SKILLS")" != "$AGENTS" ]; then
  echo "sync-skills: WARN $GEMINI_SKILLS is not symlinked to $AGENTS (run ~/Projects/agent-config/install.sh)"
fi

if [ "${#agent_paths[@]}" -gt 0 ] && [ -d "$HOME/.agents/.git" ]; then
  if git -C "$HOME/.agents" add -A -- "${agent_paths[@]}" >/dev/null 2>&1; then
    git -C "$HOME/.agents" commit -qm "auto-sync: update myskills registry" -- "${agent_paths[@]}" >/dev/null 2>&1 || failed=1
  else
    failed=1
  fi
fi
if [ "$failed" -eq 1 ]; then
  echo "sync-skills: WARN registry update incomplete — inspect links and git status manually"
fi
exit 0
