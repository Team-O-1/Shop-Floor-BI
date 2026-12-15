# Shop Floor BI

API на FastAPI для расследования недовыпуска на производстве. Ответ содержит ход проверки, факты, идентификаторы таблиц и документов. Локальный профиль запускается на трёх синтетических наборах данных.

## Локальный запуск

Из корня репозитория с Python 3.12:

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m backend.main
```

[Swagger UI](http://127.0.0.1:8000/docs) · [OpenAPI JSON](http://127.0.0.1:8000/openapi.json) · [Проверка готовности](http://127.0.0.1:8000/health)

Создайте демосессию через `POST /api/sessions` с телом `{"dataset":"overlap"}`. Передайте полученный токен в заголовке `X-Session-Token` на `POST /api/query`. Вопрос для проверки — «Почему смена отстала от плана на S-102 и что изменится, если вернуть час работы?».

## Подключение фронтенда и хостинг

Точка входа ASGI — `backend.api:app`. Маршруты находятся в [routes.py](backend/api/routes.py), схемы запросов и ответов — в [schemas.py](backend/api/schemas.py). Для подключения фронтенда используйте `/openapi.json`. Для отдельного домена фронтенда задайте `CORS_ORIGINS` в окружении бекенда по примеру из [.env.example](.env.example).

## Тесты

```bash
python -m pytest -q
python -m flake8 .
```
