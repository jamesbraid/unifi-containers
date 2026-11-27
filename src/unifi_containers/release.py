"""The release model: one regex, one place, one answer.

A git tag names a release completely — `network/10.4.57-1`, `unifi-os/5.1.21-3`.
Product prefixes are exact and a revision is always present.

`network` and `unifi-os` release GA upstream versions only: the firmware API
they pin from lists GA builds alone. `unifi-os-rc` is a separate product for
one purpose — UniFi OS Server 6 exists only as a release candidate, and Network
11 runs on nothing older. Its versions are pinned by hand from the community
releases API, which states each release's stage, so `-rc` is a fact about the
version rather than a label. Being its own product, it can never move another
product's names: an RC never becomes `latest`.
"""

import re
from dataclasses import dataclass

from packaging.version import Version

IMAGES = {
    "network": "ghcr.io/jamesbraid/unifi-network",
    "unifi-os": "ghcr.io/jamesbraid/unifi-os-server",
    "unifi-os-rc": "ghcr.io/jamesbraid/unifi-os-server",
}

_GA_VARIANTS = {"base": "", "sim": "-sim", "seeded": "-seeded"}

#: Every variant a product publishes, and the suffix its version tag carries
#: after the upstream version. Network 11 has no simulation mode, so the RC lane
#: has no -sim. Its upgrade variant ships Network 10.x with 11.x staged, for the
#: database migration only an upgrade performs; the migrated variants ship a
#: fixture site that has already been through it, with the legacy firewall or
#: zone-based beforehand. Variant names are shell-safe: workflows build
#: variables from them.
VARIANTS = {
    "network": _GA_VARIANTS,
    "unifi-os": _GA_VARIANTS,
    "unifi-os-rc": {
        "base": "-rc",
        "seeded": "-rc-seeded",
        "upgrade": "-rc-upgrade",
        "migrated": "-rc-migrated",
        "migrated_zbf": "-rc-migrated-zbf",
    },
}

_GA_GLOBALS = {"latest": "base", "sim": "sim", "seeded": "seeded"}

#: The unqualified floating names a product's highest release carries, and the
#: variant each one tracks.
GLOBALS = {
    "network": _GA_GLOBALS,
    "unifi-os": _GA_GLOBALS,
    "unifi-os-rc": {
        "rc": "base",
        "rc-seeded": "seeded",
        "rc-upgrade": "upgrade",
        "rc-migrated": "migrated",
        "rc-migrated-zbf": "migrated_zbf",
    },
}

#: Anchored and exhaustive. A tag that does not match is not a release, and
#: callers are expected to say so rather than guess. Retired `-rc` tags no longer
#: match, which is what keeps them out of every build-number decision.
TAG_RE = re.compile(
    r"^(?P<product>network|unifi-os|unifi-os-rc)/(?P<upstream>\d+\.\d+\.\d+)-(?P<revision>\d+)$"
)


@dataclass(frozen=True)
class Release:
    product: str
    upstream: str  # 10.4.57
    revision: int  # 1

    @property
    def image(self):
        return IMAGES[self.product]

    @property
    def version(self):
        """The published image tag: what a consumer pins."""
        return f"{self.upstream}-{self.revision}"

    @property
    def git_tag(self):
        return f"{self.product}/{self.version}"


def parse(git_tag):
    """A Release from a git tag, or None if the tag is not a release."""
    match = TAG_RE.match(git_tag)
    if not match:
        return None
    return Release(
        product=match.group("product"),
        upstream=match.group("upstream"),
        revision=int(match.group("revision")),
    )


def releases_for(tags, product):
    """Every release of `product` in `tags`; anything that is not a release tag does not match."""
    parsed = (parse(tag) for tag in tags)
    return [r for r in parsed if r is not None and r.product == product]


def builds_of(tags, product, upstream):
    """Every build of one upstream version."""
    return [r for r in releases_for(tags, product) if r.upstream == upstream]


def highest(tags, product):
    """The greatest release of `product`, or None.

    `version` is valid PEP 440 as it stands — `10.4.57-1` is post-release 1 of
    10.4.57 — so `packaging` orders builds and versions for us.
    """
    pool = releases_for(tags, product)
    return max(pool, key=lambda r: Version(r.version)) if pool else None


def next_release(tags, product, upstream):
    """The next release to cut for `upstream`: revision 1, or one past its highest revision."""
    same = builds_of(tags, product, upstream)
    revision = max((r.revision for r in same), default=0) + 1
    return Release(product=product, upstream=upstream, revision=revision)


def is_highest_stable(tags, release):
    """True when `release` tops its product's releases, so it carries the global names."""
    top = highest(tags + [release.git_tag], release.product)
    return top is not None and Version(top.version) == Version(release.version)


def is_highest_build(tags, release):
    """True when no later build of this upstream version exists.

    Every published tag slides, so this is what stops re-running an older
    build's release workflow from pointing a tag back at the older image.
    """
    same = builds_of(tags, release.product, release.upstream)
    return all(r.revision <= release.revision for r in same)


def version_tags(release):
    """The version-level names this release's variants are pushed to, one per variant.

    Build numbers are a git concept and never appear here.
    """
    return {
        variant: f"{release.upstream}{suffix}"
        for variant, suffix in VARIANTS[release.product].items()
    }


def global_tags(release, is_top):
    """The unqualified floating names, which follow the product's highest release."""
    return list(GLOBALS[release.product]) if is_top else []


def sliding_tags(release, is_newest_build, is_top):
    """Every GHCR name that ends up pointing at this release. For reporting.

    Empty for anything but the newest build: see `is_highest_build`.
    """
    if not is_newest_build:
        return []
    return list(version_tags(release).values()) + global_tags(release, is_top)
