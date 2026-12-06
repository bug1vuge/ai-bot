#!/usr/bin/env bash
# Автоматическая выкладка: раз в минуту (таймер guide-autodeploy.timer) проверяет ветку main
# в GitHub и выкладывает новые коммиты:
#   • бот  (bug1vuge/ai-bot)          — только если тесты GitHub Actions прошли; при сбое — откат;
#   • сайт (bug1vuge/aibezlesa-site)  — сборка на сервере; если сборка упала, работает прежняя версия.
# Об итоге сообщает администраторам в Telegram. Ключи и токены в GitHub не нужны: репозитории публичные,
# сервер сам забирает изменения.
#
# Журнал:  journalctl -u guide-autodeploy -n 50
# Вручную: sudo systemctl start guide-autodeploy
set -uo pipefail

BOT_REPO="${BOT_REPO:-bug1vuge/ai-bot}"
SITE_REPO="${SITE_REPO:-bug1vuge/aibezlesa-site}"
BRANCH=main
APP_DIR=/opt/guide-bot
BOT_SRC=/opt/guide-bot-src
SITE_SRC=/opt/aibezlesa-site
STATE=/var/lib/guide-deploy
CI_WAIT_MIN=20        # если проверки в GitHub так и не появились — выкладываем без них

mkdir -p "$STATE"
exec 9>/run/lock/guide-autodeploy.lock
flock -n 9 || exit 0   # предыдущая выкладка ещё идёт

ENVTOOL="python3 $APP_DIR/deploy/set_env.py $APP_DIR/.env"
log() { echo "$(date '+%F %T') $*"; }

notify() {  # сообщение администраторам бота; без токена или при недоступности Telegram — только журнал
  local text="$1" token proxy admins id
  token=$($ENVTOOL BOT_TOKEN 2>/dev/null) || return 0
  admins=$($ENVTOOL ADMIN_IDS 2>/dev/null | tr ',;' '  ')
  proxy=$($ENVTOOL TELEGRAM_PROXY 2>/dev/null)
  [[ -n "$token" && -n "$admins" ]] || return 0
  for id in $admins; do
    curl -fs --max-time 15 ${proxy:+--proxy "$proxy"} -o /dev/null \
      --data-urlencode "chat_id=$id" --data-urlencode "text=$text" \
      --data "disable_web_page_preview=true" \
      "https://api.telegram.org/bot$token/sendMessage" || log "уведомление не отправлено ($id)"
  done
}

remote_sha() { git ls-remote "https://github.com/$1.git" "refs/heads/$BRANCH" 2>/dev/null | cut -f1; }

ci_state() {  # ok | fail | pending | none — итог проверок GitHub Actions для коммита
  curl -fs --max-time 15 -H "Accept: application/vnd.github+json" \
    "https://api.github.com/repos/$1/commits/$2/check-runs?per_page=100" | python3 -c '
import json, sys
try:
    runs = json.load(sys.stdin).get("check_runs", [])
except ValueError:
    print("pending"); sys.exit()
if not runs:
    print("none")
elif any(r["status"] != "completed" for r in runs):
    print("pending")
elif all(r["conclusion"] in ("success", "skipped", "neutral") for r in runs):
    print("ok")
else:
    print("fail")' 2>/dev/null || echo pending
}

subject() { git -C "$1" log -1 --format='%h %s' 2>/dev/null; }

# ---------------------------------------------------------------- бот
deploy_bot() {
  local sha; sha=$(remote_sha "$BOT_REPO")
  [[ -n "$sha" ]] || { log "бот: GitHub недоступен"; return; }
  [[ "$sha" == "$(cat "$STATE/bot.sha" 2>/dev/null)" ]] && return
  [[ "$sha" == "$(cat "$STATE/bot.failed" 2>/dev/null)" ]] && return

  local ci; ci=$(ci_state "$BOT_REPO" "$sha")
  if [[ "$ci" == none ]]; then
    local seen; seen=$(awk -v s="$sha" '$1==s{print $2}' "$STATE/bot.seen" 2>/dev/null)
    [[ -n "$seen" ]] || { seen=$(date +%s); echo "$sha $seen" > "$STATE/bot.seen"; }
    (( $(date +%s) - seen > CI_WAIT_MIN * 60 )) && ci=ok || ci=pending
  fi
  case "$ci" in
    pending) log "бот: ${sha:0:7} ждёт проверок GitHub Actions"; return ;;
    fail)
      echo "$sha" > "$STATE/bot.failed"
      log "бот: ${sha:0:7} не выложен — тесты не прошли"
      notify "❌ Бот не обновлён: тесты в GitHub не прошли (${sha:0:7}). Работает прежняя версия."
      return ;;
  esac

  if [[ -d "$BOT_SRC/.git" ]]; then
    git -C "$BOT_SRC" fetch -q --depth 1 origin "$BRANCH" && git -C "$BOT_SRC" reset -q --hard FETCH_HEAD
  else
    rm -rf "$BOT_SRC" && git clone -q --depth 1 --branch "$BRANCH" "https://github.com/$BOT_REPO.git" "$BOT_SRC"
  fi || { log "бот: не удалось скачать код"; return; }
  # пока проверяли тесты, в main мог прийти ещё коммит — выложим его, когда его проверки пройдут
  [[ "$(git -C "$BOT_SRC" rev-parse HEAD)" == "$sha" ]] || { log "бот: в main новый коммит, жду его проверок"; return; }

  log "бот: выкладываю $(subject "$BOT_SRC")"
  if bash "$BOT_SRC/deploy/update.sh" "$BOT_SRC"; then
    echo "$sha" > "$STATE/bot.sha"
    notify "✅ Бот обновлён: $(subject "$BOT_SRC")"
  else
    echo "$sha" > "$STATE/bot.failed"
    notify "❌ Бот не обновлён: после перезапуска не отвечал, вернул прежнюю версию. Коммит: $(subject "$BOT_SRC"). Журнал: journalctl -u guide-autodeploy -n 80"
  fi
}

# ---------------------------------------------------------------- сайт
deploy_site() {
  [[ -d /var/www/aibezlesa ]] || return 0      # сайт на этом сервере не размещён
  local sha; sha=$(remote_sha "$SITE_REPO")
  [[ -n "$sha" ]] || { log "сайт: GitHub недоступен"; return; }
  [[ "$sha" == "$(cat "$STATE/site.sha" 2>/dev/null)" ]] && return
  [[ "$sha" == "$(cat "$STATE/site.failed" 2>/dev/null)" ]] && return

  log "сайт: выкладываю ${sha:0:7}"
  if SITE_REPO="https://github.com/$SITE_REPO.git" bash "$APP_DIR/deploy/site.sh"; then
    git -C "$SITE_SRC" rev-parse HEAD > "$STATE/site.sha"
    notify "✅ Сайт обновлён: $(subject "$SITE_SRC")"
  else
    echo "$sha" > "$STATE/site.failed"
    notify "❌ Сайт не обновлён: сборка не прошла (${sha:0:7}). Работает прежняя версия. Журнал: journalctl -u guide-autodeploy -n 80"
  fi
}

deploy_bot
deploy_site
