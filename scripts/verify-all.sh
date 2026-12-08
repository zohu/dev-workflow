#!/bin/sh
set -eu

# Full local verification gate for dev-workflow (invoked via `mise run verify`).
python3 -B -m unittest discover -s tests -v

py39_checked=0
if [ -x /usr/bin/python3 ]; then
  sys_py_ver="$(/usr/bin/python3 -B -c 'import sys; print(f"{sys.version_info[0]}.{sys.version_info[1]}")' 2>/dev/null || true)"
  case "$sys_py_ver" in
    3.9|3.10)
      printf '[verify] Running fallback repo rules on Python %s (/usr/bin/python3)\n' "$sys_py_ver"
      /usr/bin/python3 -B -m unittest discover -s tests -p "test_repo_rules.py" -v
      /usr/bin/python3 -B -m unittest discover -s tests -p "test_team*.py" -v
      py39_checked=1
      ;;
  esac
fi
if [ "$py39_checked" -eq 0 ]; then
  printf '[verify] Note: Python 3.9/3.10 interpreter not found at /usr/bin/python3 (fallback check skipped)\n'
fi

python3 -B skills/z-git/scripts/workflow.py doctor --strict --repo .

stray="$(find skills hosts/t3 -name "__pycache__" -o -name "*.pyc")"
if [ -n "$stray" ]; then
  printf 'Error: unexpected Python bytecode in workflow skills or T3 resources:\n%s\n' "$stray" >&2
  exit 1
fi
