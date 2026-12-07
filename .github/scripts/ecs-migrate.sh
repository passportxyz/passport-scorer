#!/usr/bin/env bash
# Runs `python manage.py migrate --noinput` as a one-off ECS task, so the
# database schema is ahead of the code before the services move to it.
#
#   ecs-migrate.sh <service-name> <docker-tag>
#
# The task copies the service's task definition and network configuration,
# with the image switched to <docker-tag>: the service still runs the old
# image at this point, and the old image doesn't have the new migrations.
# Exits non-zero unless the migrate task ran and exited 0.
#
# The repository is public, so nothing here prints ARNs, subnets or the task
# definition; the migrate output is in the task's CloudWatch logs.
set -euo pipefail

service=$1
docker_tag=$2
container=${ECS_MIGRATE_CONTAINER:-scorer}
family="${service}-migrate"
max_wait_seconds=${ECS_MIGRATE_TIMEOUT_SECONDS:-2400}
export AWS_PAGER=""

cluster=""
for arn in $(aws ecs list-clusters --query 'clusterArns[]' --output text); do
  status=$(aws ecs describe-services --cluster "$arn" --services "$service" \
    --query 'services[0].status' --output text)
  if [ "$status" = "ACTIVE" ]; then
    cluster=$arn
    break
  fi
done
if [ -z "$cluster" ]; then
  echo "::error::No ECS cluster has an active $service service" >&2
  exit 1
fi

service_json=$(aws ecs describe-services --cluster "$cluster" --services "$service" \
  --query 'services[0].{taskDefinition: taskDefinition, network: networkConfiguration}' --output json)
service_task_def=$(jq -r '.taskDefinition' <<<"$service_json")
network=$(jq -c '.network' <<<"$service_json")

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

aws ecs describe-task-definition --task-definition "$service_task_def" \
  --query 'taskDefinition' --output json |
  jq --arg family "$family" --arg tag "$docker_tag" --arg container "$container" '
    {family: $family, taskRoleArn, executionRoleArn, networkMode, containerDefinitions,
     volumes, requiresCompatibilities, cpu, memory, runtimePlatform, ephemeralStorage}
    | with_entries(select(.value != null))
    | .containerDefinitions |= map(
        if .name == $container then .image = (.image | sub(":[^:/]+$"; ":" + $tag)) else . end)
  ' >"$work/task-def.json"

image_tag=$(jq -r --arg container "$container" \
  '.containerDefinitions[] | select(.name == $container) | .image | split(":") | last' "$work/task-def.json")
if [ "$image_tag" != "$docker_tag" ]; then
  echo "::error::Could not point the $container container at image tag $docker_tag" >&2
  exit 1
fi

task_def=$(aws ecs register-task-definition --cli-input-json "file://$work/task-def.json" \
  --query 'taskDefinition.taskDefinitionArn' --output text)
# Each run registers a revision; retire it once the task is done with it.
trap 'aws ecs deregister-task-definition --task-definition "$task_def" >/dev/null || true; rm -rf "$work"' EXIT

overrides=$(jq -cn --arg container "$container" \
  '{containerOverrides: [{name: $container, command: ["python", "manage.py", "migrate", "--noinput"]}]}')

run_json=$(aws ecs run-task --cluster "$cluster" --task-definition "$task_def" \
  --launch-type FARGATE --network-configuration "$network" --overrides "$overrides" \
  --started-by github-actions-migrate --output json)
task=$(jq -r '.tasks[0].taskArn // empty' <<<"$run_json")
if [ -z "$task" ]; then
  echo "::error::The migrate task did not start: $(jq -r '[.failures[].reason] | join(", ")' <<<"$run_json")" >&2
  exit 1
fi
echo "Migrate task started with image tag $docker_tag; waiting for it to stop"

# `aws ecs wait tasks-stopped` gives up after 10 minutes, so wait in rounds.
deadline=$((SECONDS + max_wait_seconds))
until aws ecs wait tasks-stopped --cluster "$cluster" --tasks "$task" 2>/dev/null; do
  if [ "$SECONDS" -ge "$deadline" ]; then
    echo "::error::The migrate task was still running after ${max_wait_seconds}s" >&2
    exit 1
  fi
  echo "Migrate task still running"
done

result=$(aws ecs describe-tasks --cluster "$cluster" --tasks "$task" --output json |
  jq -c --arg container "$container" \
    '.tasks[0] | {stopCode, exitCode: ([.containers[] | select(.name == $container) | .exitCode][0])}')
exit_code=$(jq -r '.exitCode // empty' <<<"$result")
if [ -z "$exit_code" ]; then
  echo "::error::The migrate task stopped without running (stop code $(jq -r '.stopCode' <<<"$result"))" >&2
  exit 1
fi
if [ "$exit_code" != "0" ]; then
  echo "::error::migrate exited with code $exit_code; see the task's CloudWatch logs" >&2
  exit 1
fi
echo "Migrations applied"
