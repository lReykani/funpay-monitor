# FunPay Monitor (ChatGPT Plus/Trial) — бесплатный запуск 24/7 через GitHub Actions

Бот проверяет категорию FunPay «Аккаунты ChatGPT» (https://funpay.com/lots/1355/) и присылает в Telegram новые подходящие лоты: Plus/Trial, продажа, цена до 250 ₽, рейтинг продавца от 4★, без «общий/shared/аренда/family» в подробном описании. Здесь он запускается по расписанию GitHub Actions — компьютер можно выключать.

## Файлы

- `funpay_monitor.py` — скрипт монитора (Python 3, только стандартная библиотека);
- `config.json` — настройки фильтров (токен и chat_id сюда НЕ вписываются — они берутся из секретов GitHub);
- `.github/workflows/monitor.yml` — расписание и шаги запуска.

## Установка (один раз)

1. Создайте на github.com новый **публичный** репозиторий, например `funpay-monitor` (тип Public: в приватном бесплатные минуты Actions быстро закончатся).
2. Загрузите в него файлы из этой папки:
   - `funpay_monitor.py`, `config.json`, `README.md` — через «Add file → Upload files»;
   - `.github/workflows/monitor.yml` — через «Add file → Create new file»: в поле имени вставьте `.github/workflows/monitor.yml`, вставьте содержимое файла и нажмите «Commit changes». (Скрытую папку `.github` проводник Windows не показывает, поэтому файл workflow удобнее создать через веб-интерфейс.)

   **Быстрый вариант через git:** в папке `J:\funpay_monitor_github` уже создан локальный репозиторий с первым коммитом. Создайте на GitHub пустой публичный репозиторий `funpay-monitor` (без README и .gitignore) и выполните в этой папке:
   ```
   git remote add origin https://github.com/ВАШ_ЛОГИН/funpay-monitor.git
   git push -u origin main
   ```
   При первом push Git Credential Manager может открыть браузер для входа в GitHub.
3. Откройте Settings → Secrets and variables → Actions → вкладка Secrets → New repository secret. Добавьте два секрета:
   - `TELEGRAM_BOT_TOKEN` — токен бота от @BotFather;
   - `TELEGRAM_CHAT_ID` — ваш chat_id (поле `telegram_chat_id` из файла `J:\funpay_monitor\config.json`).
   Значения секретов не видны в публичном репозитории.
4. Откройте вкладку Actions → выберите «FunPay monitor» → Run workflow (первый запуск можно сделать вручную).
5. Первый запуск — базовый: он запоминает все текущие лоты и ничего не присылает. Дальше каждые ~5 минут проверяются только новые лоты, о подходящих бот пишет в Telegram.

## Важно

- Расписание GitHub Actions не секунда в секунду: запуск может задерживаться на 5–15 минут (иногда больше) — это нормально для бесплатного варианта.
- Состояние (просмотренные лоты) хранится в кэше Actions; если оно потеряется, следующий запуск просто снова запомнит текущие лоты как базу, без спама.
- Не запускайте одновременно локальную версию (`start_monitor.bat`) и GitHub Actions — иначе уведомления могут дублироваться.
- Чтобы изменить фильтры (цена, рейтинг, стоп-слова) — отредактируйте `config.json` прямо в репозитории.
- Workflow раз в сутки делает служебный коммит `.keepalive`, чтобы GitHub не отключал расписание после 60 дней без активности.
