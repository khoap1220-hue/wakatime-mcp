FROM python:3.12-slim
WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir .
ENV WAKATIME_API_KEY="waka_00000000-0000-0000-0000-000000000000"
ENTRYPOINT ["wakatime-mcp"]
