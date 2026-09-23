#!/usr/bin/env bash
set -euo pipefail
# Build the OTA container image and push to ECR.
# Run from the REPO ROOT (ota-experiment/) AFTER the ECR repo exists.
#   AWS_REGION=eu-west-1 IMAGE_TAG=latest ./build_and_push.sh

REGION="${AWS_REGION:-eu-west-1}"
REPO_NAME="fleetlyx-ota-container"
TAG="${IMAGE_TAG:-latest}"

ACCOUNT_ID="$(aws sts get-caller-identity --query Account --output text)"
ECR="${ACCOUNT_ID}.dkr.ecr.${REGION}.amazonaws.com"
REPO_URL="${ECR}/${REPO_NAME}"

echo "==> ECR login: ${ECR}"
aws ecr get-login-password --region "$REGION" | docker login --username AWS --password-stdin "$ECR"

echo "==> build (context = repo root, platform linux/amd64 for Fargate)"
docker build --platform linux/amd64 -f container/Dockerfile -t "${REPO_URL}:${TAG}" .

echo "==> push ${REPO_URL}:${TAG}"
docker push "${REPO_URL}:${TAG}"

echo "==> done: ${REPO_URL}:${TAG}"
