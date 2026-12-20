# MLflow tracking server + model registry for AWS (ECS Fargate): PostgreSQL backend (RDS), artefacts in S3.
# The same MLflow version as the training image (training/requirements.txt), so runs logged on Hyperstack and the
# registry entries the registrar Lambda writes read the same way. The command comes from the ECS task (deploy/terraform/modules/services).
# SQLAlchemy pinned too: from 2.1 a bare postgresql:// means psycopg 3, so the ECS command names its driver
# (postgresql+psycopg2://) and the image installs exactly that driver.
FROM python:3.12.16-slim-bookworm

COPY requirements.txt constraints.txt /tmp/
# every package at its tested version, transitive ones included (constraints.txt)
ENV PIP_CONSTRAINT=/tmp/constraints.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt \
 && useradd --create-home --uid 1000 mlflow
USER mlflow
WORKDIR /home/mlflow
EXPOSE 5000
CMD ["mlflow", "server", "--host", "0.0.0.0", "--port", "5000"]
