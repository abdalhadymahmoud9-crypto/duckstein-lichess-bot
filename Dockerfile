FROM python:3.11-slim
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
RUN curl -sSL -o sf.tar https://github.com/official-stockfish/Stockfish/releases/download/sf_17.1/stockfish-ubuntu-x86-64-avx2.tar \
 && tar -xf sf.tar && mv stockfish/stockfish-ubuntu-x86-64-avx2 /app/stockfish && chmod +x /app/stockfish && rm -rf sf.tar stockfish
COPY bot.py run.py ./
ENV ENGINE_PATH=/app/stockfish
EXPOSE 8080
CMD ["python", "run.py"]
