FROM python:3.13-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
ENV DADOS_DIR=/dados PRODUCAO=1 ATRAS_DE_PROXY=1
VOLUME /dados
CMD ["python", "server.py"]
