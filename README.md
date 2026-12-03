# Бот уведомлений для онлайн-записи
Render: New → Blueprint → этот репозиторий. Задать BOT_TOKEN и FIREBASE_SERVICE_ACCOUNT (CRON_KEY создаётся сам).
GitHub → Settings → Secrets and variables → Actions: секрет CRON_KEY (как в Render), переменная BOT_URL (адрес сервиса).
Напоминания бот проверяет сам каждые 5 минут. Бесплатный сервер засыпает без запросов, поэтому нужен внешний монитор (например, UptimeRobot), открывающий адрес сервиса каждые 5 минут. Workflow в GitHub остаётся запасным.
Токены и ключи в репозиторий не добавлять.
