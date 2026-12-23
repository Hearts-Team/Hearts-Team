# Sourced by rollout.sh only for SSM deployments, while holding .deploy.lock.
# Keep full registry/repository references. Docker creation times are not release history.
repo=${candidate%@*}
history=.hearts-releases.json

is_release() {
  [[ $1 == "$repo@"* && ${1#*@} =~ ^sha256:[0-9a-f]{64}$ ]]
}

remove_unused() {
  local ref=$1 users
  is_release "$ref" || return 1
  users=$(docker ps -aq --filter "ancestor=$ref") || return 1
  [[ -z $users ]] || return 0
  # Some containerd versions repeat the canonical digest in RepoTags.
  docker image inspect "$ref" | jq -e --arg ref "$ref" '
    .[0] | .RepoDigests == [$ref] and (((.RepoTags // []) - [$ref]) == [])' >/dev/null || return 1
  docker image rm --no-prune "$ref"
}

clean_releases() {
  local current=$1 rollback=$2 refs ref
  is_release "$current" || return 1
  [[ -z $rollback ]] || is_release "$rollback" || return 1
  refs=$(docker image ls --digests --no-trunc --format json |
    jq -r --arg repo "$repo" 'select(.Repository == $repo and .Tag == "<none>"
      and (.Digest | startswith("sha256:"))) | .Repository + "@" + .Digest' | sort -u) || return 1
  while IFS= read -r ref; do
    [[ -n $ref && $ref != "$current" && $ref != "$rollback" && $ref != "$candidate" ]] || continue
    remove_unused "$ref" || echo "Warning: kept $ref" >&2
  done <<< "$refs"
}

prior_release() {
  jq -er --arg active "$previous" 'select(.current == $active) | .previous | strings' "$history"
}

enough_space() {
  local free
  free=$(df -Pm /var/lib/containerd | awk 'NR==2 {print $4}') || return 1
  [[ $free =~ ^[0-9]+$ && $free -ge 2200 ]]
}

prepare_image() {
  is_release "$candidate" && [[ $repo == */hearts-dev ]] || return 1
  if ! docker image inspect "$candidate" >/dev/null 2>&1; then
    if has_browser "$incoming" && ! enough_space; then
      # Never guess the rollback image on first adoption or after manual changes.
      local prior
      if [[ $previous_health == healthy && -f $history ]] && prior=$(prior_release); then
        clean_releases "$previous" "$prior" || echo 'Warning: skipped pre-pull cleanup' >&2
      fi
      enough_space || { echo 'Browser deployment needs 2200 MiB free before pull' >&2; return 1; }
    fi
    new_image=1
    trap discard_failed EXIT
  fi
  docker pull "$candidate"
}

discard_failed() {
  if [[ $new_image == 1 && $candidate != "$previous" ]]; then
    if [[ -e $history ]] && ! jq -e --arg ref "$candidate" \
      '.current != $ref and .previous != $ref' "$history" >/dev/null; then
      echo 'Warning: keeping failed image to protect rollback history' >&2
      return 0
    fi
    remove_unused "$candidate" || echo 'Warning: could not remove failed image' >&2
  fi
}

retain_releases() {
  local prior=$previous
  if [[ $candidate == "$previous" ]]; then
    prior=$(prior_release) || return 1
  else
    if [[ -n $previous ]]; then
      is_release "$previous" && [[ $previous_health == healthy ]] || return 1
    else
      [[ ! -e $history && ! -e $backup ]] || return 1
      : > "$backup" || return 1
    fi
    jq -n --arg current "$candidate" --arg previous "$previous" --rawfile compose "$backup" \
      '{current:$current,previous:$previous,previous_compose:$compose}' > "$stage/releases.json" || return 1
    mv -f "$stage/releases.json" "$history" || return 1
  fi
  clean_releases "$candidate" "$prior"
}
