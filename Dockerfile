ARG BASE_IMAGE=public.ecr.aws/docker/library/python:3.12-slim
FROM ${BASE_IMAGE}

WORKDIR /app
ENV PYTHONUNBUFFERED=1
ENV PORT=8000

RUN pip install --no-cache-dir ortools highspy

COPY service ./service
COPY tests ./tests
COPY data ./data

EXPOSE 8000 8080
CMD ["python", "-m", "service.main"]
