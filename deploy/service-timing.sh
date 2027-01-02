#!/usr/bin/env bash
# Read only completed events after rollout has released the deployment lock.
set -euo pipefail
read -r since until < "$1"
project=$(docker compose --profile browser config --format json | jq -er '.name | select(length > 0)')
docker events --since "$since" --until "$until" --format json \
  --filter type=container --filter "label=com.docker.compose.project=$project" |
  jq -rs '
    def one(action):
      map(select(.event == action)) | if length == 1 then .[0] else null end;
    def duration($stage; $a; $b):
      select($a and $b and $b.time >= $a.time) |
      "DEPLOY_SERVICE \(.[0].service) \($stage) \((($b.time - $a.time) / 1000000) | round)ms";

    map(.Actor.Attributes as $labels |
        select((($labels["com.docker.compose.oneoff"] // "") | ascii_downcase) == "false") |
        {service: $labels["com.docker.compose.service"], id: .Actor.ID,
         time: .timeNano, event: .Action, signal: $labels.signal} |
        select((.service == "api" or .service == "browser") and .id and (.time | type == "number"))) |
    group_by(.service)[] |
    map(select(.event == "kill" and .signal == "15")) as $terms |
    one("die") as $die |
    one("start") as $start |
    one("health_status: healthy") as $healthy |
    (select(($terms | length) == 1 and $terms[0].id == $die.id) |
      duration("stop"; $terms[0]; $die)),
    (select($die.id != $start.id and ($terms | all(.id == $die.id))) |
      duration("replace"; $die; $start)),
    (select($start.id == $healthy.id) | duration("ready"; $start; $healthy))
  '
