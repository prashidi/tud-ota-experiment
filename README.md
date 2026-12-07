# ota-experiment

Code, infrastructure and experiment harness for the MSc thesis *DevSecOps Architecture Comparison for Secure and Sustainable OTA Update Delivery in Connected Vehicles* (Patrick Kingombe Rashidi, TU Dublin, 2026).

The study runs one OTA firmware-verification pipeline unchanged on three AWS execution substrates and compares them on latency, security detection and modelled energy:

| Arm | Substrate | Front door |
|---|---|---|
| Serverless on-demand | AWS Lambda, 2048 MB (about 1.16 vCPU) | API Gateway, HTTPS |
| Serverless provisioned | Same Lambda artefact, provisioned concurrency of 50 | API Gateway, HTTPS |
| Container | ECS on Fargate, 2 tasks of 1 vCPU / 2 GB, gunicorn 4 workers x 2 threads | Application Load Balancer, HTTP |

All arms run in eu-west-1 with Python 3.12.

## How the pipeline works

`shared/pipeline.py` holds all the verification logic and has no dependency on Lambda, Flask or HTTP. Its single entry point, `process_ota(request)`, runs three stages in order and stops at the first failure:

1. **Vehicle authentication**: HMAC-SHA256 token over the vehicle ID, compared in constant time.
2. **Package signature verification**: ECDSA P-256 with SHA-256, checked against the operator's trusted public key.
3. **Rollout-wave scheduling**: the vehicle is assigned to one of four waves from a hash of its ID.

Each stage is timed, and the response reports either the wave and dispatch time or the stage that failed. The two adapters (`serverless/handler.py` and `container/app.py`) only receive the request, call `process_ota()`, write the decision to DynamoDB and emit CloudWatch metrics.

## Repository layout

```
ota-experiment/
├── shared/pipeline.py          the shared verification pipeline
├── serverless/                 Lambda adapter and build script
├── container/                  Flask adapter, Dockerfile, gunicorn config
├── infra/
│   ├── serverless/             Lambda, API Gateway, DynamoDB, IAM, alarms
│   ├── serverless-provisioned/ version, alias and provisioned concurrency (50)
│   └── container/              ECS, ECR, ALB, security groups, IAM, alarms
├── experiments/
│   ├── exp1_performance.py     concurrency sweep (1, 5, 10, 25, 50)
│   ├── exp2_security.py        200 requests, 25% malicious, 4 attack types, seed 42
│   ├── exp3_energy.py          energy model applied to the Experiment 1 aggregate
│   ├── test_pipeline.py        unit tests for the shared pipeline
│   ├── smoke_test.py           post-deploy check
│   └── smoke_pc.py             provisioned-concurrency check
├── analysis/
│   ├── aggregate.py            pools Experiment 1 trials -> exp1_aggregate.{csv,json}
│   └── aggregate_exp2.py       pools Experiment 2 trials -> exp2_aggregate.{csv,json}
├── results/trials/             one result file per trial
├── run_experiments.sh          runs the Experiment 1 and 2 trials for one arm
├── build_and_push.sh           builds and pushes the container image to ECR
├── RUNBOOK.md                  every command needed to reproduce the study
└── pubkey.pem                  trusted ECDSA P-256 public key
```

## Prerequisites

- An AWS account and credentials with permission to create the resources above
- Terraform (tested with v1.16.1)
- Docker (tested with 29.7.2), able to build `linux/amd64` images
- Python 3.12
- For the experiments: a load generator in eu-west-1. The study used a t3.medium EC2 instance reached through AWS Systems Manager. This is the only component not defined in Terraform.

## Deploy

Each arm is a separate Terraform stack with its own state. All three share the same region, HMAC secret and trusted public key, which must have identical values in every stack so that one set of signed requests validates on every arm. Supply the secret and key at apply time. Do not leave them in a `terraform.tfvars` file, which can silently override the values the harness uses (see thesis §4.9.3).

Deploy in this order:

1. **Serverless on-demand**: `terraform init` and `terraform apply` in `infra/serverless/`. The Lambda package is built by `serverless/build.sh` during apply.
2. **Serverless provisioned**: apply `infra/serverless-provisioned/`. It reuses the `OTAAudit` table from step 1, so it must come second.
3. **Container**: apply `infra/container/` in two phases. Create the ECR repository first, run `build_and_push.sh`, then apply the rest of the stack.

`RUNBOOK.md` gives the exact commands, variables and order.

The provisioned arm is billed for its 50 warm environments whether or not traffic flows. Deploy it only for a measurement window and destroy it straight afterwards.

## Run the experiments

The scripts read the target endpoint from `OTA_API_URL` and the arm name from `VARIANT`.

1. Run `experiments/smoke_test.py` (and `experiments/smoke_pc.py` for the provisioned arm) to confirm the deployment.
2. Run `run_experiments.sh` for each arm. It runs three Experiment 1 trials and three Experiment 2 trials and writes each one under `results/trials/`.
3. When all arms are done, run `analysis/aggregate.py` and `analysis/aggregate_exp2.py`.
4. Run `experiments/exp3_energy.py` for each arm. It reads `exp1_aggregate.json`.

Accept a dataset only if every performance level recorded 50 accepted requests and the security false-positive rate was zero. A run where every request is rejected usually means the deployed secret and the harness secret differ.

## Tear down

Run `terraform destroy` in each stack directory. The ECR repository is marked `force_delete`, so it is removed with its images.

## Results in brief

- The container had the lowest median latency at every concurrency level: about 4.2 times lower than on-demand serverless at concurrency 1 and 1.3 times lower at concurrency 50.
- The tail crossed over. Serverless had the higher tail at low load, and the container had the higher P95 at concurrency 25 and 50, once requests outnumbered its 16 worker slots.
- Provisioned concurrency removed cold starts but gave no latency benefit under sustained load.
- All arms detected 100% of attacks with 0% false positives. Mean time to detect was about 9.7 ms on the container against about 31 ms on serverless, following latency.
- Under the energy model, the network term was over 99.5% of per-request energy, so the arms could not be separated on energy.

See Chapter 6 of the thesis for the full results and Section 6.5 for the threats to validity.

## Limitations

The container is reached over HTTP and the serverless arms over HTTPS, the client runs in the same region, only a 3.5 KB payload was tested, and energy is modelled from published constants rather than metered.
