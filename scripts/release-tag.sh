# shellcheck shell=bash
# The release tag grammar for shell: vX.Y.Z on the stable channel, -dev.N appended on the dev one,
# and a nested lane's tags carry the lane dir as a prefix (yamlenv/v1.1.0); a published package
# version is the tag after its `v`. release_channels.py holds the same constants for Python,
# and test_release_tag.py pins them equal, pins the copies that cannot read either (move-major-tag
# trigger, the cliff configs' tag_pattern) and fails any other spelling. Source it; it sets no
# shell options.
RELEASE_VERSION='[0-9]+\.[0-9]+\.[0-9]+'
# The dev suffix as a literal, for globs, parameter expansions and minting a tag.
RELEASE_DEV_MARK='-dev.'
RELEASE_DEV="${RELEASE_DEV_MARK//./\\.}[0-9]+"
RELEASE_LANE='[A-Za-z0-9._/-]+'

# release_tag_re <stable|dev|any> [lane]: the anchored ERE of the lane's tags on that channel, any
# meaning either. An empty lane or `.` is the root, `*` any lane or the root.
release_tag_re() {
  local prefix='' suffix
  case "${2:-}" in
    '' | .) ;;
    '*') prefix="(${RELEASE_LANE}/)?" ;;
    *) prefix="$(release_tag_quote "$2")/" ;;
  esac
  case "$1" in
    stable) suffix='' ;;
    dev) suffix=$RELEASE_DEV ;;
    any) suffix="(${RELEASE_DEV})?" ;;
    *)
      printf 'release_tag_re: channel must be stable, dev or any, not %s\n' "$1" >&2
      return 2
      ;;
  esac
  printf '^%sv%s%s$' "$prefix" "$RELEASE_VERSION" "$suffix"
}

release_tag_quote() { # <text> -> text with every ERE metacharacter escaped
  printf '%s' "$1" | sed -e 's/[][\.|(){}?+*^$]/\\&/g'
}

# release_tags_at <stable|dev> <lane> <commit>: the lane's tags of that channel at <commit>, one per
# line, nothing when none; fails when git cannot list them.
release_tags_at() {
  local re tags
  re=$(release_tag_re "$1" "$2") || return 2
  tags=$(git tag --points-at "$3") || return 1
  grep -E -- "$re" <<<"$tags" || [ "$?" = 1 ]
}

# release_dev_tags_of <stable tag>: its dev tags (<tag>-dev.N), one per line, nothing when none;
# fails when git cannot list them.
release_dev_tags_of() {
  local tags
  tags=$(git tag --list "$1*") || return 1
  grep -E -- "^$(release_tag_quote "$1")${RELEASE_DEV}\$" <<<"$tags" || [ "$?" = 1 ]
}
