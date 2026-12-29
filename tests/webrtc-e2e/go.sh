#!/bin/bash
RJ=/home/eddie/.claude/skills/root-job-runner/scripts/rj
{ echo "SC=$1; JS=${2:-drv.js}; E=/tmp/claude-1000/e2e"; grep -v '^SC=' /tmp/claude-1000/e2e/rundrv.sh; } | $RJ e2e-$1-$$
