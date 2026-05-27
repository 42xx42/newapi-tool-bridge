FROM python:3.12-slim

WORKDIR /app

COPY LICENSE /app/LICENSE
COPY tool_bridge.py /app/tool_bridge.py

EXPOSE 8080

CMD ["python", "/app/tool_bridge.py"]
