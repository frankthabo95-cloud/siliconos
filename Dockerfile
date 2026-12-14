# SiliconOS on-prem image — EDA tools + engine, zero Colab, zero uploads.
# Customer RTL/PDK files are mounted at runtime and never leave the host:
#   docker build -t siliconos .
#   docker run --rm -v "$PWD:/work" -w /work siliconos \
#       siliconos run --config profiles/uart_nangate45.yaml
#
# OpenROAD is not in Ubuntu apt; installed via micromamba (litex-hub +
# conda-forge), same route as setup_eda.sh / the Colab notebook.
FROM ubuntu:22.04

ENV DEBIAN_FRONTEND=noninteractive \
    MAMBA_ROOT_PREFIX=/opt/mamba-root \
    PATH=/opt/eda-env/bin:/usr/local/bin:$PATH

RUN apt-get update -qq && apt-get install -y -qq \
      curl bzip2 ca-certificates python3 python3-pip git \
    && rm -rf /var/lib/apt/lists/*

RUN mkdir -p /opt/bin \
    && curl -Ls https://micro.mamba.pm/api/micromamba/linux-64/latest \
       | tar -xvj -C /opt bin/micromamba \
    && /opt/bin/micromamba create -y -p /opt/eda-env \
       -c litex-hub -c conda-forge openroad yosys iverilog verilator \
    && /opt/bin/micromamba clean -a -y

WORKDIR /siliconos
COPY . /siliconos
RUN pip3 install --no-cache-dir pyyaml pydantic numpy \
    && pip3 install --no-cache-dir -e . \
    && mkdir -p .tools && ln -sfn /opt/eda-env .tools/eda-env

# Smoke checks at build time (fail the build if tools are broken).
RUN yosys -V && openroad -version && siliconos profiles

ENTRYPOINT ["siliconos"]
CMD ["--help"]
