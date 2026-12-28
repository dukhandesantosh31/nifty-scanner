#!/usr/bin/env bash
# Runs a scanner every 5 minutes (20 s after each 5-min candle closes) inside one
# GitHub Actions job, because GitHub's own cron is often 10-40 min late.
# usage: loop.sh <script.py> <state_file> <max_minutes> [stop_hhmm_IST]
SCRIPT=$1; STATE=$2; MAXMIN=$3; STOP=${4:-}
end=$((SECONDS + MAXMIN*60))
git config user.name bot; git config user.email bot@users.noreply.github.com
save() {
  [ -f "$STATE" ] || return 0
  git add "$STATE"; git diff --cached --quiet && return 0
  git commit -qm "state $SCRIPT"
  for i in 1 2 3; do git pull --rebase -q && git push -q && return 0; sleep 3; done
}
while :; do
  git pull -q --rebase || true   # pick up code changes without restarting
  python "$SCRIPT" || echo "scan failed"
  save
  [ -n "$FORCE_DATE" ] && break
  if [ -n "$STOP" ] && [ "$(TZ=Asia/Kolkata date +%H%M)" -gt "$STOP" ]; then break; fi
  wait=$(( 300 - $(date +%s) % 300 + 20 ))
  [ $((SECONDS + wait)) -ge $end ] && break
  sleep $wait
done
