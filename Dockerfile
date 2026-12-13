FROM python:3.12-slim
WORKDIR /app
COPY relay-direct.py wsframing.py ./
EXPOSE 7860
CMD ["python3", "relay-direct.py"]
