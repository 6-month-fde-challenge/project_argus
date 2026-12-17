# MLflow tracking server + model registry for AWS (ECS Fargate): PostgreSQL backend (RDS), artefacts in S3.
# The same MLflow version as the training image (training/requirements.txt), so runs logged on Hyperstack and the
# registry entries the registrar Lambda writes read the same way. The command comes from the ECS task (ecs.tf).
FROM python:3.12-slim

RUN pip install --no-cache-dir mlflow==3.18.0 psycopg2-binary==2.9.10 boto3==1.40.30 \
 && useradd --create-home --uid 1000 mlflow
USER mlflow
WORKDIR /home/mlflow
EXPOSE 5000
CMD ["mlflow", "server", "--host", "0.0.0.0", "--port", "5000"]
