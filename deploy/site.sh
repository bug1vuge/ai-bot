#!/usr/bin/env bash
# Сборка и публикация сайта на этом сервере (рядом с ботом, тот же домен).
#   sudo bash /opt/guide-bot/deploy/site.sh            — взять свежую версию из GitHub и выложить
# Вызывается из install.sh; для обновления сайта после новых коммитов запускайте его отдельно.
# Сайт собирается в новую папку и подменяется одной операцией: посетители не видят полусобранную версию.
# Если сборка упала, продолжает работать предыдущая версия.
set -euo pipefail

APP_DIR=/opt/guide-bot
SITE_REPO="${SITE_REPO:-https://github.com/bug1vuge/aibezlesa-site.git}"
SITE_BRANCH="${SITE_BRANCH:-main}"
SRC=/opt/aibezlesa-site
WWW=/var/www/aibezlesa
KEEP=3

say()  { echo -e "\n\033[1;35m==> $*\033[0m"; }
die()  { echo -e "\033[1;31m[x] $*\033[0m"; exit 1; }
[[ $EUID -eq 0 ]] || die "Запустите с правами администратора: sudo bash $0"

envget() { python3 "$APP_DIR/deploy/set_env.py" "$APP_DIR/.env" "$1" 2>/dev/null || true; }

# ---------------------------------------------------------------- Node.js 22
need_node=1
if command -v node >/dev/null; then
  major=$(node -p 'process.versions.node.split(".")[0]' 2>/dev/null || echo 0)
  [[ "$major" -ge 20 ]] && need_node=0
fi
if [[ $need_node == 1 ]]; then
  say "Устанавливаю Node.js 22 (нужен только для сборки сайта)"
  apt-get install -y ca-certificates curl gnupg git
  curl -fsSL https://deb.nodesource.com/setup_22.x | bash -
  apt-get install -y nodejs
fi
command -v git >/dev/null || apt-get install -y git

# ---------------------------------------------------------------- исходники
say "Беру сайт из $SITE_REPO ($SITE_BRANCH)"
if [[ -d "$SRC/.git" ]]; then
  git -C "$SRC" fetch --depth 1 origin "$SITE_BRANCH"
  git -C "$SRC" reset --hard FETCH_HEAD
  git -C "$SRC" clean -fdx -e node_modules
else
  rm -rf "$SRC"
  git clone --depth 1 --branch "$SITE_BRANCH" "$SITE_REPO" "$SRC"
fi
echo "Версия: $(git -C "$SRC" log -1 --format='%h %s')"

# ---------------------------------------------------------------- сборка
say "Собираю сайт"
cd "$SRC"
npm ci --no-audit --no-fund --loglevel=error
bot_name="$(envget SITE_BOT_USERNAME)"
BASE_PATH=/ \
VITE_API_URL=/ \
VITE_BOT_USERNAME="${bot_name:-ai_bez_lesa_bot}" \
VITE_SELLER_EMAIL="$(envget SELLER_EMAIL)" \
  npm run build
[[ -f dist/index.html && -d dist/assets ]] || die "Сборка не создала dist/index.html — сайт не обновлён."

# ---------------------------------------------------------------- публикация
release="$WWW/releases/$(date +%Y%m%d-%H%M%S)"
mkdir -p "$WWW/releases"
cp -a dist "$release"
chmod -R a+rX "$release"
ln -sfn "$release" "$WWW/current.new"
mv -Tf "$WWW/current.new" "$WWW/current"
# старые версии (кроме последних $KEEP) удаляем
ls -1dt "$WWW"/releases/*/ 2>/dev/null | tail -n +$((KEEP + 1)) | xargs -r rm -rf
chmod a+rX "$WWW" "$WWW/releases"

say "Сайт опубликован: $release"
echo "Бесплатные главы для бота: $WWW/current/free"
