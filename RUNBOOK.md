# OTA Experiment — Reproduction Runbook

Stand up the three arms (serverless on-demand, container, serverless provisioned
concurrency), run the three experiments across all of them, aggregate, and tear
everything down. All three arms run the same `shared/pipeline.py`; only the
substrate differs.

## Prerequisites
- AWS CLI authenticated to the target account; region **eu-west-1** for every arm.
- Terraform and Docker installed (Docker only for the container image build).
- The **same** `vehicle_secret` and the **same** trusted key for every arm.
- `.trusted_key_pair.json` present in the repo root, or `TRUSTED_PRIVATE_KEY_PEM`
  exported — this is the key the harness signs with and the arms are deployed to trust.

> Secret handling: pass the secret explicitly with `-var` on every apply. Do not rely
> on a `terraform.tfvars` file being picked up — a precedence mismatch there caused a
> silent all-rejected run (see thesis section 4.9.3). After each apply, verify the
> deployed value before trusting a run.


## 1. Serverless (on-demand)
    export VEHICLE_SECRET="<your secret>"
    cd infra/serverless
    terraform init
    terraform apply \
    -var="vehicle_secret=$VEHICLE_SECRET" \
    -var="trusted_public_key_pem=$(cat ../pubkey.pem)"
    terraform output -raw ota_api_url     # the URL

## 2. Container (two-phase: ECR must exist before the image is pushed)
    cd infra/container
    terraform init
    terraform apply -target=aws_ecr_repository.ota -var="vehicle_secret=$VEHICLE_SECRET" -var="trusted_public_key_pem=$(cat ../pubkey.pem)"
    cd ../.. && AWS_REGION=eu-west-1 IMAGE_TAG=latest ./build_and_push.sh
    cd infra/container
    terraform apply -var="vehicle_secret=$VEHICLE_SECRET" -var="trusted_public_key_pem=$(cat ../pubkey.pem)"
    terraform output -raw ota_api_url     # URL (and health_url)

## 3. Serverless (provisioned concurrency) — apply AFTER step 1 (reuses OTAAudit)
    cd infra/serverless-provisioned
    terraform init
    terraform apply -var="vehicle_secret=$VEHICLE_SECRET" -var="trusted_public_key_pem=$(cat ../pubkey.pem)"
    terraform output -raw ota_api_url     #  the URL

## 4. Smoke-test each endpoint (expect 3/3)
    export VEHICLE_SECRET="$VEHICLE_SECRET"
    python3 experiments/smoke_test.py "<each ota_api_url>"

## 5. In-region load generator
Run the experiments from a small EC2 instance in eu-west-1 (reached over SSM), not
from a laptop, so client-to-region RTT does not enter the latency measurements
(thesis section 4.9.2, and the single-region note in Threats to Validity). Copy the
repo and the trusted key to the instance and run steps 6-7 there.
> NOTE: this host is provisioned by hand; it is not managed by the Terraform in this repo.

## 6. Run trials for every arm (3 trials each by default)
    VARIANT=serverless              OTA_API_URL="<sls url>"  VEHICLE_SECRET="<SECRET>" N_TRIALS=3 bash run_experiments.sh
    VARIANT=container               OTA_API_URL="<ctr url>"  VEHICLE_SECRET="<SECRET>" N_TRIALS=3 bash run_experiments.sh
    VARIANT=serverless-provisioned  OTA_API_URL="<pc url>"   VEHICLE_SECRET="<SECRET>" N_TRIALS=3 bash run_experiments.sh

## 7. Aggregate and run the energy model
    python3 analysis/aggregate.py      --variants serverless container serverless-provisioned
    python3 analysis/aggregate_exp2.py --variants serverless container serverless-provisioned
    VARIANT=serverless              python3 experiments/exp3_energy.py
    VARIANT=container               python3 experiments/exp3_energy.py
    VARIANT=serverless-provisioned  python3 experiments/exp3_energy.py

## 8. Accept the dataset only if
- every exp1 level recorded `n_accepted = 50` (no silent auth failure), and
- exp2 false-positive rate is 0% on every arm.
Otherwise re-check the deployed secret (section 4.9.3) and re-run.

## 9. Teardown (stop the cost clock)
    cd infra/serverless-provisioned && terraform destroy -var="vehicle_secret=<SECRET>" -var="trusted_public_key_pem=<PEM>"
    cd ../container                 && terraform destroy -var="vehicle_secret=<SECRET>" -var="trusted_public_key_pem=<PEM>"
    cd ../serverless                && terraform destroy -var="vehicle_secret=<SECRET>" -var="trusted_public_key_pem=<PEM>"
    # terminate the load-generator EC2 instance

Testing the pipeline:
`PYTHONPATH=. python3 experiments/test_pipeline.py`