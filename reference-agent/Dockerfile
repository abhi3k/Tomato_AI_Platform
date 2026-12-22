FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .

ENV OPENAI_BASE_URL=http://gateway:8000/v1
EXPOSE 8500
CMD ["uvicorn", "web:app", "--host", "0.0.0.0", "--port", "8500"]
