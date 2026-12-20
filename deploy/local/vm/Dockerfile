# The local rehearsal's stand-in for a Hyperstack training VM (deploy/local/rehearse.py training): what the image
# "Ubuntu Server 22.04 LTS R550 CUDA 12.4 with Docker" brings - Ubuntu 22.04, Docker (the CLI here: the containers run
# on this machine's Docker, as the VM's own engine would run them), the NVIDIA Container Toolkit (the GPU comes in with
# --gpus all), python3, tmux, curl, sudo - and the user `ubuntu`. The retrain Lambda's cloud-init script runs in it
# unchanged. Never pushed, never used on AWS; `rehearse.py down` removes it.
FROM docker:29.1.3-cli AS docker
FROM docker/compose-bin:v2.40.3 AS compose
FROM ubuntu:jammy-20250819
ARG NVIDIA_TOOLKIT=1.17.8-1
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      ca-certificates curl gnupg python3 sudo tmux \
 && curl -fsSL https://nvidia.github.io/libnvidia-container/gpgkey \
      | gpg --dearmor -o /usr/share/keyrings/nvidia-container-toolkit-keyring.gpg \
 && curl -fsSL https://nvidia.github.io/libnvidia-container/stable/deb/nvidia-container-toolkit.list \
      | sed 's#deb https://#deb [signed-by=/usr/share/keyrings/nvidia-container-toolkit-keyring.gpg] https://#g' \
      > /etc/apt/sources.list.d/nvidia-container-toolkit.list \
 && apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      nvidia-container-toolkit=${NVIDIA_TOOLKIT} nvidia-container-toolkit-base=${NVIDIA_TOOLKIT} \
      libnvidia-container-tools=${NVIDIA_TOOLKIT} libnvidia-container1=${NVIDIA_TOOLKIT} \
 && rm -rf /var/lib/apt/lists/*
COPY --from=docker /usr/local/bin/docker /usr/bin/docker
COPY --from=compose /docker-compose /usr/libexec/docker/cli-plugins/docker-compose
# ubuntu, with passwordless sudo as on the VM; sudo keeps the rehearsal's emulator settings (on a real VM they are
# never set: uploads go to AWS)
# the docker group, as Docker's package creates it on the VM image (setup_vm.sh adds ubuntu to it)
RUN groupadd -f docker \
 && (id -u ubuntu >/dev/null 2>&1 || useradd -m -s /bin/bash ubuntu) \
 && echo 'ubuntu ALL=(ALL) NOPASSWD:ALL' > /etc/sudoers.d/ubuntu \
 && echo 'Defaults env_keep += "AWS_ENDPOINT_URL ARGUS_AWS_CLI_NETWORK"' > /etc/sudoers.d/rehearsal \
 && chmod 440 /etc/sudoers.d/ubuntu /etc/sudoers.d/rehearsal
