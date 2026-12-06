# Upgrade-fixture variant of the UniFi OS Server test target: the seeded
# variant with an older Network app installed and the next release already
# downloaded, so a test can write state on the old version and then upgrade
# that same data in place, with no internet:
#   docker exec <container> python3 -m unifi_runtime.upgrade
# returns once the new app has migrated its database, and leaves
# /unifi/upgrade.json and /unifi/id-mapping.json (old id -> new id, per type)
# on the data volume. See unifi_runtime/upgrade.py.
#
# Network 11 is why: it moves the database from MongoDB to PostgreSQL and
# re-keys every id, and only an upgraded 10.x database shows it.
#
# The release is downloaded by the product's own updater, the same as the
# base image's app install, and kept in the image rather than under /data so
# it is not copied onto every volume.
#
# Build against a seeded image whose app is the version to upgrade FROM:
#   docker build --build-arg BASE_IMAGE=unifi-os-server:6.0.21-app10-seeded \
#     --build-arg UPGRADE_APP_VERSION=11.0.104-37279-1 unifi-os/upgrade/
ARG BASE_IMAGE=ghcr.io/jamesbraid/unifi-os-server:rc-seeded
FROM ${BASE_IMAGE}

ARG UPGRADE_APP_VERSION
LABEL org.unifi-containers.upgrade-network-version="${UPGRADE_APP_VERSION}"

# What a harness may rely on in this variant: the org.unifi-containers.interface
# label (schemas/interface.schema.json). Docker replaces a label rather than
# merging it, so this restates all of it. Its source is
# unifi_containers.testing.interface("uos-upgrade"); a CI test fails when they disagree.
LABEL org.unifi-containers.interface='{"schema":1,"readiness":{"port":9099,"method":"GET","path":"/readyz","latched":true},"credentials":{"api":"unifi-os","username":"admin","password":"admin"},"api_key_file":"/unifi/api-key","upgrade":{"command":["python3","-m","unifi_runtime.upgrade"],"result_file":"/unifi/upgrade.json","id_mapping_file":"/unifi/id-mapping.json"}}'

RUN set -e \
 && test -n "${UPGRADE_APP_VERSION}" \
 && python3 -m unifi_runtime.vendorcheck \
 && mkdir -p /data/uos/tmp /data/unifi-core/config /data/unifi-core/logs /tmp/dpkg-hooks \
 && for f in /etc/dpkg/dpkg.cfg.d/*; do grep -q systemd-cat "$f" && mv "$f" /tmp/dpkg-hooks/ || true; done \
 && uos runnable install unifi --version "${UPGRADE_APP_VERSION}" --download-only \
 && for f in /tmp/dpkg-hooks/*; do [ -e "$f" ] && mv "$f" /etc/dpkg/dpkg.cfg.d/; done \
 && rmdir /tmp/dpkg-hooks \
 && mkdir -p /usr/local/share/unifi-containers/upgrade \
 && mv /data/uos/downloads/*.deb /usr/local/share/unifi-containers/upgrade/ \
 && test "$(dpkg-deb -f /usr/local/share/unifi-containers/upgrade/unifi_*.deb Version)" = "${UPGRADE_APP_VERSION}" \
 && rm -rf /data/uos/downloads /data/uos_uuid /data/unifi-core/logs/*
