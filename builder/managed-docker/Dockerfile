# This image contains tools/configuration only. Session credentials are injected
# separately by the runtime and must never be baked into image layers.
FROM docker:28.3.3-dind
RUN apk add --no-cache python3 bash coreutils util-linux shadow tar xz ca-certificates skopeo
COPY akernel-image-bridge /opt/akernel-image-bridge
COPY image_bridge_guest.py /usr/lib/akernel/image_bridge_guest.py
COPY docker_network_guest.py /usr/lib/akernel/docker_network_guest.py
COPY compose.py managed_images.py oci_archive.py /usr/lib/akernel/
RUN mkdir -p /usr/local/libexec/akernel && \
    mv /usr/local/bin/docker /usr/local/libexec/akernel/docker
COPY docker-client.sh /usr/local/bin/docker
RUN chmod 0755 /opt/akernel-image-bridge /usr/local/bin/docker && \
    test -x /usr/local/libexec/akernel/docker && bash -n /usr/local/bin/docker && \
    test -s /usr/lib/akernel/managed_images.py && test -s /usr/lib/akernel/oci_archive.py && \
    skopeo --version && test -s /etc/containers/policy.json && \
    test -s /usr/lib/akernel/compose.py && \
    test -s /usr/lib/akernel/image_bridge_guest.py && \
    test -s /usr/lib/akernel/docker_network_guest.py && \
    python3 -m py_compile /usr/lib/akernel/*.py
