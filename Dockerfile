# Verity rip queue in a container: `verity serve` with every tool it needs.
#
#   docker compose up -d --build        (see compose.yaml and docker/README.md)
#
# MakeMKV is downloaded from makemkv.com and built here, on your machine, during the
# build (its licence doesn't allow handing out a ready-made image with it inside).
# Build without it: --build-arg MAKEMKV=0 (DVDs then rip through FFmpeg + libdvdcss).

ARG FEDORA=42

FROM registry.fedoraproject.org/fedora:${FEDORA} AS base
ARG DVDCSS=1
RUN dnf -y install \
        "https://mirrors.rpmfusion.org/free/fedora/rpmfusion-free-release-$(rpm -E %fedora).noarch.rpm" \
    && if [ "$DVDCSS" = 1 ]; then dnf -y install rpmfusion-free-release-tainted \
         && dnf -y install libdvdcss; fi \
    && dnf -y install --allowerasing \
        ffmpeg cdparanoia cdrdao flac mkvtoolnix libdiscid \
        python3 python3-numpy python3-mutagen python3-pip python3-setuptools python3-wheel \
        util-linux systemd-udev shadow-utils lsscsi \
    && dnf -y install python3-discid || true \
    && dnf clean all

# ---------------------------------------------------------------- MakeMKV (built locally)
FROM base AS makemkv
ARG MAKEMKV=1
ARG MAKEMKV_VERSION=1.18.4
COPY docker/makemkv/ /src-dl/
RUN mkdir -p /stage && if [ "$MAKEMKV" = 1 ]; then \
      dnf -y install gcc-c++ make openssl-devel expat-devel zlib-devel ffmpeg-devel \
          which file tar gzip \
      && mkdir -p /src && cd /src \
      && for part in oss bin; do \
           f="makemkv-$part-${MAKEMKV_VERSION}.tar.gz"; \
           if [ -f "/src-dl/$f" ]; then cp "/src-dl/$f" .; \
           else curl -fSL --retry 4 --retry-delay 5 -A "Mozilla/5.0 (X11; Linux x86_64)" \
                     -o "$f" "https://www.makemkv.com/download/$f"; fi; \
           mkdir -p "/src/$part" && tar xzf "$f" -C "/src/$part" --strip-components=1 || { echo "makemkv.com sent a web page instead of $f (it blocks some networks)."; \
             echo "Download makemkv-oss and makemkv-bin ${MAKEMKV_VERSION} in a browser, put them in docker/makemkv/ and build again."; exit 1; }; \
         done \
      && cd /src/oss && ./configure --disable-gui --prefix=/usr \
      && make -j"$(nproc)" && make install DESTDIR=/stage \
      && cd /src/bin && mkdir -p tmp && echo accepted > tmp/eula_accepted \
      && make install PREFIX=/usr DESTDIR=/stage ; \
    fi

# ---------------------------------------------------------------- Verity
FROM base
COPY --from=makemkv /stage/ /
RUN echo /usr/lib > /etc/ld.so.conf.d/makemkv.conf && ldconfig
COPY pyproject.toml README.md LICENSE /opt/verity-src/
COPY verity /opt/verity-src/verity
RUN python3 -m pip install --no-deps --no-build-isolation --no-cache-dir \
        --root-user-action=ignore /opt/verity-src \
    && rm -rf /opt/verity-src
COPY docker/entrypoint.sh /usr/local/bin/verity-entrypoint
RUN chmod 755 /usr/local/bin/verity-entrypoint

ENV HOME=/config XDG_CONFIG_HOME=/config PUID=1000 PGID=1000 PYTHONUNBUFFERED=1
VOLUME ["/config"]
EXPOSE 8642
HEALTHCHECK --interval=60s --timeout=5s --start-period=20s \
    CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8642/', timeout=4)"
ENTRYPOINT ["verity-entrypoint"]
CMD ["serve"]
