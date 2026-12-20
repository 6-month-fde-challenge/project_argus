FROM pytorch/pytorch:2.14.0-cuda12.6-cudnn9-runtime

# PIP_BREAK_SYSTEM_PACKAGES: the base image's Python is a PEP 668 system install; this container runs one app only
ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_BREAK_SYSTEM_PACKAGES=1 \
    HF_HOME=/workspace/.hf_cache \
    TOKENIZERS_PARALLELISM=false

WORKDIR /workspace

COPY requirements.txt constraints.txt ./
# every pip install (here, and in the scoring image built on this one) takes the tested versions of every package,
# transitive ones included (constraints.txt)
ENV PIP_CONSTRAINT=/workspace/constraints.txt
RUN pip install --retries 10 --timeout 120 -r requirements.txt

# spaCy NER models for Presidio (redact stage): lg for production, sm for the smoke profile. Pinned to spaCy 3.8.
ARG SPACY_MODELS=https://github.com/explosion/spacy-models/releases/download
RUN pip install --retries 10 --timeout 120 \
        "${SPACY_MODELS}/en_core_web_lg-3.8.0/en_core_web_lg-3.8.0-py3-none-any.whl" \
        "${SPACY_MODELS}/en_core_web_sm-3.8.0/en_core_web_sm-3.8.0-py3-none-any.whl"

# argus_features: the feature + prompt library shared by training and the scoring API (which builds FROM this image).
# PYTHONPATH makes both packages importable from any working directory.
ENV PYTHONPATH=/workspace
COPY argus_features ./argus_features
COPY argus_ft ./argus_ft
COPY configs ./configs

# data/, outputs/ and the HF cache are bind-mounted by docker-compose so they survive the container
CMD ["python", "-m", "argus_ft.pipeline", "--config", "configs/prod_a100.yaml"]
