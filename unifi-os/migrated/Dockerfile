# Migrated variant of the UniFi OS Server test target: the seeded variant
# with a fixture site already on it, written on the older Network app and
# upgraded in place, so a test starts from a database Network 11's migration
# has re-keyed, in one boot.
#
# fixture.tgz is produced at release time by `unifi-containers make-migrated`
# (boot the -upgrade image, seed one of every re-keyed object, run the
# upgrade, stop cleanly, snapshot /unifi). It is never committed to git. It
# carries the record of that upgrade, at fixed paths:
#   /unifi/fixture-report.json  old id -> new id -> the migrator's mapping,
#                               per seeded object; references still holding
#                               old ids; watched fields that changed
#   /unifi/fixture-before.json, /unifi/fixture-after.json, /unifi/id-mapping.json
#
# devices/ comes from the same run: each emulated device's saved unifi-emu
# state, named for its MAC, and request.json, the whole fleet as one
# unifi-emu-herder request. It lives outside /unifi because anything there is
# copied into the consumer's data volume and would read as console state. A
# consumer resumes the fleet from it; see the README. Whether the console takes
# the resumed devices back is not yet measured.
#
# Docker copies image content at a VOLUME path into a fresh volume on first
# run, the way the network lane's seeded image works.
#
# Build against the seeded image whose app is the upgrade's target:
#   docker build --build-arg BASE_IMAGE=ghcr.io/jamesbraid/unifi-os-server:6.0.21-rc-seeded \
#     --build-arg FIXTURE=default unifi-os/migrated/
ARG BASE_IMAGE=ghcr.io/jamesbraid/unifi-os-server:rc-seeded
FROM ${BASE_IMAGE}

# default (the legacy firewall, converted by the upgrade) or zbf (zone-based
# before the upgrade, with a custom zone and policy).
ARG FIXTURE
LABEL org.unifi-containers.fixture="${FIXTURE}"

# What a harness may rely on in this variant: the org.unifi-containers.interface
# label (schemas/interface.schema.json). Docker replaces a label rather than
# merging it, so this restates all of it. Its source is
# unifi_containers.testing.interface("uos-migrated"); a CI test fails when they disagree.
LABEL org.unifi-containers.interface='{"schema":1,"readiness":{"port":9099,"method":"GET","path":"/readyz","latched":true},"credentials":{"api":"unifi-os","username":"admin","password":"admin"},"api_key_file":"/unifi/api-key","fixture":{"report_file":"/unifi/fixture-report.json","before_file":"/unifi/fixture-before.json","after_file":"/unifi/fixture-after.json","id_mapping_file":"/unifi/id-mapping.json","upgrade_result_file":"/unifi/upgrade.json"},"emulated_devices":{"state_dir":"/usr/local/share/unifi-containers/devices","herder_request":"/usr/local/share/unifi-containers/devices/request.json"}}'

RUN test -n "${FIXTURE}"

ADD fixture.tgz /unifi/
COPY devices/ /usr/local/share/unifi-containers/devices/
