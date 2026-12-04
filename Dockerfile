FROM python:3.12-alpine
COPY cli/javsubs_cli.py /app/javsubs_cli.py
COPY deploy/runner.py /app/runner.py
CMD ["python3", "-u", "/app/runner.py"]
