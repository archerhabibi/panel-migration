#!/usr/bin/env bash
# Both migrations in order: 3x-ui -> PasarGuard, then Mirza -> Melorin.
#   [LIVE=1] [RESELLER_BOTS=bots.json] migrate_all.sh plan|apply|verify XUI_BACKUP MIRZA_DUMP [resellers,comma,separated]
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"
[[ $# -ge 3 && $1 =~ ^(plan|apply|verify)$ ]] || { sed -n '2,3p' "$0"; exit 1; }
cmd=$1 xui=$2 mirza=$3 resellers=${4:-}
echo "=== 3x-ui -> PasarGuard ($cmd)"
python3 -B xui2pg.py "$cmd" --source "$xui"
echo "=== Mirza -> Melorin ($cmd)"
python3 -B mirza2melorin.py "$cmd" --mirza "$mirza" ${resellers:+--resellers "$resellers"} ${LIVE:+--live} ${RESELLER_BOTS:+--reseller-bots "$RESELLER_BOTS"}
