#!/usr/bin/env bash
# Быстрое обновление кода бота из готовой копии репозитория — без вопросов и без перенастройки сервера.
#   sudo bash deploy/update.sh /путь/к/репозиторию
# Вызывается автоматической выкладкой (deploy/autodeploy.sh). Настройки (.env), база и PDF не трогаются.
# Если после перезапуска бот не отвечает на /health, возвращается предыдущая версия кода.
set -euo pipefail

SRC="${1:?Укажите папку с новой версией кода}"
APP_DIR=/opt/guide-bot
PREV=/opt/guide-bot.prev
APP_USER=guidebot
SERVICE=guide-bot

die() { echo "[x] $*" >&2; exit 1; }
[[ $EUID -eq 0 ]] || die "Запустите с правами администратора"
[[ -f "$SRC/bot/main.py" ]] || die "В $SRC нет кода бота"
[[ -f "$APP_DIR/.env" ]] || die "Бот ещё не установлен: сначала sudo bash deploy/install.sh"
command -v rsync >/dev/null || apt-get install -y rsync >/dev/null

ENVTOOL="python3 $APP_DIR/deploy/set_env.py $APP_DIR/.env"
PORT=$($ENVTOOL WEB_PORT)
[[ "$PORT" =~ ^[0-9]+$ ]] || PORT=8080

CODE_RSYNC=(rsync -a --delete --exclude=/.git --exclude=/.env --exclude=/data --exclude=/venv
            --exclude=__pycache__ --exclude='/wheels/*win_amd64*')

healthy() {
  for _ in $(seq 1 45); do
    sleep 1
    systemctl is-active --quiet "$SERVICE" || continue
    curl -fs --max-time 3 "http://127.0.0.1:$PORT/health" >/dev/null && return 0
  done
  return 1
}

# 1. снимок текущего кода — для отката
"${CODE_RSYNC[@]}" "$APP_DIR/" "$PREV/"

# 2. новый код
"${CODE_RSYNC[@]}" "$SRC/" "$APP_DIR/"
if ! cmp -s "$APP_DIR/requirements.txt" "$PREV/requirements.txt"; then
  echo "Изменились библиотеки Python — устанавливаю"
  "$APP_DIR/venv/bin/pip" install --disable-pip-version-check -q -r "$APP_DIR/requirements.txt"
fi
$ENVTOOL PRODUCTS_FILE products.json >/dev/null
chown -R "$APP_USER:$APP_USER" "$APP_DIR"
chmod 600 "$APP_DIR/.env"

# 3. перезапуск и проверка
systemctl restart "$SERVICE"
if healthy; then
  # скрипт выкладки тоже мог обновиться
  install -m 755 "$APP_DIR/deploy/autodeploy.sh" /usr/local/sbin/guide-autodeploy
  echo "Бот обновлён и отвечает"
  exit 0
fi

echo "Бот не поднялся после обновления — возвращаю предыдущую версию" >&2
journalctl -u "$SERVICE" -n 30 --no-pager >&2 || true
"${CODE_RSYNC[@]}" "$PREV/" "$APP_DIR/"
if ! cmp -s "$APP_DIR/requirements.txt" "$SRC/requirements.txt"; then
  "$APP_DIR/venv/bin/pip" install --disable-pip-version-check -q -r "$APP_DIR/requirements.txt" || true
fi
chown -R "$APP_USER:$APP_USER" "$APP_DIR"
systemctl restart "$SERVICE"
healthy && echo "Предыдущая версия работает" >&2
exit 1
