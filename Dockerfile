FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
# копируем все модули проекта (bot.py + config.py, db.py, wizard.py и т.д.)
COPY *.py .

# БД храним в /data, чтобы переживала пересборку контейнера
ENV DB_PATH=/data/reminders.db
VOLUME ["/data"]

CMD ["python", "bot.py"]
